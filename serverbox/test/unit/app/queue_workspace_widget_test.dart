import 'package:fl_lib/fl_lib.dart' show SegmentedTabs;
import 'package:flutter/gestures.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:server_box/core/gpu_queue/presentation.dart';
import 'package:server_box/core/utils/gpu_queue_theme.dart';
import 'package:server_box/view/page/gpu_queue/swipe_delete.dart';
import 'package:server_box/view/page/gpu_queue/version_dialog.dart';
import 'package:server_box/view/page/gpu_queue/workspace.dart';

void main() {
  final task = <String, dynamic>{
    'id': 'private-task-id',
    'name': '长任务名称 · ${'实验比较与日志检查' * 12}',
    'project': 'project-one',
    'state': 'failed',
    'resources': {'gpus': 1, 'memory_gb': 80},
  };
  Future<void> show(
    WidgetTester tester,
    Widget body, {
    Size size = const Size(1280, 800),
    bool dark = false,
    double scale = 1,
  }) async {
    await tester.binding.setSurfaceSize(size);
    addTearDown(() => tester.binding.setSurfaceSize(null));
    await tester.pumpWidget(
      MaterialApp(
        theme: gpuQueueTheme(
          ThemeData(brightness: dark ? Brightness.dark : Brightness.light),
        ),
        home: MediaQuery(
          data: MediaQueryData(
            size: size,
            textScaler: TextScaler.linear(scale),
          ),
          child: Scaffold(body: body),
        ),
      ),
    );
    await tester.pumpAndSettle();
  }

  testWidgets(
    'mode switch gates drag handles and the notice returns to editing',
    (tester) async {
      final controller = ScrollController();
      addTearDown(controller.dispose);
      var records = [
        {
          ...task,
          'id': 'first',
          'name': 'First',
          'state': 'queued',
          'approved_at': 'fixture',
        },
        {
          ...task,
          'id': 'second',
          'name': 'Second',
          'state': 'waiting_gpu',
          'approved_at': 'fixture',
        },
        {...task, 'id': 'running', 'name': 'Running', 'state': 'running'},
      ];
      final moves = <(String, String)>[];
      var auto = true;
      late StateSetter rebuild;
      await show(
        tester,
        StatefulBuilder(
          builder: (context, update) {
            rebuild = update;
            final snapshot = records;
            return Column(
              children: [
                QueueModeSwitch(
                  auto: auto,
                  onChanged: (value) => update(() => auto = value),
                ),
                if (auto)
                  QueueAutoNotice(onEdit: () => update(() => auto = false)),
                Expanded(
                  child: QueueTaskList(
                    controller: controller,
                    tasks: snapshot,
                    draggable: !auto,
                    onMove: auto
                        ? null
                        : (source, target) => moves.add((source, target)),
                    buildRow: (context, index, handle) => QueueSwipeDelete(
                      key: ValueKey(snapshot[index]['id']),
                      onDelete: null,
                      child: QueueTaskRow(
                        task: snapshot[index],
                        selected: false,
                        onTap: () {},
                        dragHandle: handle,
                      ),
                    ),
                  ),
                ),
              ],
            );
          },
        ),
        size: const Size(390, 600),
        scale: 1.5,
      );

      final handles = find.byType(ReorderableDragStartListener);
      expect(handles, findsNothing);
      await tester.tap(find.text('切回编辑模式'));
      await tester.pumpAndSettle();
      expect(
        tester
            .widget<SegmentedTabs<bool>>(find.byType(SegmentedTabs<bool>))
            .selected,
        isFalse,
      );
      expect(handles, findsNWidgets(2));
      Future<TestGesture> dragFirst() async {
        final gesture = await tester.startGesture(
          tester.getCenter(handles.first),
          kind: PointerDeviceKind.mouse,
        );
        for (final offset in [24.0, 68.0, 40.0]) {
          await gesture.moveBy(Offset(0, offset));
          await tester.pump();
        }
        return gesture;
      }
      final gesture = await dragFirst();
      await gesture.up();
      await tester.pumpAndSettle();
      expect(moves, [('first', 'second')]);

      final staleGesture = await dragFirst();
      rebuild(() => records = [records[1], records[0], records[2]]);
      await tester.pumpAndSettle();
      await staleGesture.up();
      await tester.pumpAndSettle();
      expect(moves, hasLength(1));

      await tester.tap(find.text('Auto 模式'));
      await tester.pumpAndSettle();
      expect(handles, findsNothing);
      expect(find.text('切回编辑模式'), findsOneWidget);
      expect(moves, hasLength(1));
      expect(tester.takeException(), isNull);
    },
  );

  testWidgets('auto mode asks first and says what starts at once', (
    tester,
  ) async {
    bool? confirmed;
    await show(
      tester,
      Builder(
        builder: (context) => TextButton(
          onPressed: () async => confirmed = await confirmQueueAuto(context, 2),
          child: const Text('打开'),
        ),
      ),
    );
    await tester.tap(find.text('打开'));
    await tester.pumpAndSettle();
    expect(find.textContaining('现有 2 个准备好的任务会立即开始'), findsOneWidget);
    await tester.tap(find.text('取消'));
    await tester.pumpAndSettle();
    expect(confirmed, isFalse);
    await tester.tap(find.text('打开'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('开启'));
    await tester.pumpAndSettle();
    expect(confirmed, isTrue);
  });

  testWidgets('history cleanup confirms the count and preserves artifacts', (
    tester,
  ) async {
    bool? confirmed;
    await show(
      tester,
      Builder(
        builder: (context) => TextButton(
          onPressed: () async =>
              confirmed = await confirmQueueCleanup(context, 3),
          child: const Text('清理已结束历史'),
        ),
      ),
    );
    await tester.tap(find.text('清理已结束历史'));
    await tester.pumpAndSettle();
    expect(find.text('清理 3 条已结束历史？'), findsOneWidget);
    expect(find.textContaining('工作目录、日志与产物保留'), findsOneWidget);
    await tester.tap(find.text('取消'));
    await tester.pumpAndSettle();
    expect(confirmed, isFalse);
    await tester.tap(find.text('清理已结束历史'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('确认清理'));
    await tester.pumpAndSettle();
    expect(confirmed, isTrue);
  });

  testWidgets('row and detail render archived progress and GPU handoff', (
    tester,
  ) async {
    final record = <String, dynamic>{
      ...task,
      'state': 'completed',
      'phase': '全部步骤成功完成',
      'phase_updated_at': '2026-10-24T12:05:00Z',
      'gpu_handoff': 'returned',
      'steps': ['训练'],
      'progress': {
        'source': 'archived_training_log',
        'step_index': 0,
        'step': 803,
        'total_steps': 850,
        'updated_at': '2026-10-24T12:02:00Z',
      },
    };
    await show(
      tester,
      QueueTaskRow(task: record, selected: false, onTap: () {}),
    );
    expect(find.textContaining('阶段更新 10-24 20:05'), findsOneWidget);
    expect(find.textContaining('Step 803 / 850'), findsOneWidget);
    await show(
      tester,
      QueueTaskOverview(
        task: record,
        card: QueuePresentation.taskActionCard(record),
        actions: const {},
        tasks: [record],
        onOpenTask: (_) {},
      ),
      size: const Size(416, 640),
    );
    expect(find.textContaining('存档训练日志（训练）'), findsOneWidget);
    expect(find.text('GPU 设备已归还'), findsOneWidget);
    expect(find.byType(LinearProgressIndicator), findsNothing);
    expect(tester.takeException(), isNull);
  });

  testWidgets('version forms submit bounded fields and return the selected draft', (tester) async {
    for (final action in [QueueTaskAction.revise, QueueTaskAction.retry]) {
      final revise = action == QueueTaskAction.revise;
      final original = {
        ...task,
        'name': 'Synthetic original',
        'state': revise ? 'ready' : 'interrupted',
        'version_action': revise ? 'revise' : 'retry',
        'version': 'fixture-version',
        'digest': 'fixture-digest',
        'runtime_limit_editable': revise,
        'resources': {'gpus': 1, 'memory_gb': 24, 'estimated_hours': 2, 'type': 'H卡离线'},
      };
      expect(QueuePresentation.taskActionCard(original).secondary, contains(action));
      expect(QueuePresentation.taskActionCard(original, auto: true).secondary, isNot(contains(action)));
      String? selected;
      final requests = <Map<String, dynamic>>[];
      await show(tester, Builder(builder: (context) => TextButton(
        onPressed: () async {
          selected = await showDialog<String>(context: context, builder: (_) =>
            QueueVersionDialog(task: original, action: action, submit: (body) async {
              requests.add(body);
              return 'fixture-created';
            }));
        },
        child: Text(action.label),
      )));
      await tester.tap(find.text(action.label));
      await tester.pumpAndSettle();
      final submit = find.text(revise ? '保存为新草稿' : '生成重试草稿');
      final title = find.widgetWithText(TextFormField, '标题');
      expect(find.text('硬时限（秒）'), revise ? findsOneWidget : findsNothing);
      expect(find.text('Synthetic original'), findsOneWidget);
      await tester.enterText(title, '');
      await tester.tap(submit);
      await tester.pumpAndSettle();
      expect(requests, isEmpty);
      await tester.enterText(title, 'Synthetic new');
      if (revise) {
        final limit = find.widgetWithText(TextFormField, '硬时限（秒）');
        await tester.ensureVisible(limit);
        await tester.enterText(limit, '90');
      }
      await tester.tap(submit);
      await tester.pumpAndSettle();
      expect(selected, 'fixture-created');
      expect(requests.single, {
        'title': 'Synthetic new',
        'digest': 'fixture-digest',
        'description': '',
        'resources': {'gpus': 1, 'memory_gb': 24, 'estimated_hours': 2, 'type': 'H卡离线'},
        if (revise) 'runtime_limit_seconds': 90,
      });
    }
  });

  testWidgets('swipe reveals pale red delete but never deletes without a click', (tester) async {
    for (final dark in [false, true]) {
      var deleted = 0, opened = 0;
      await show(tester, Align(alignment: Alignment.topCenter, child: QueueSwipeDelete(
        key: ValueKey(dark),
        onDelete: () => deleted++,
        child: QueueTaskRow(task: task, selected: false, onTap: () => opened++),
      )), size: const Size(390, 600), dark: dark);
      final button = find.widgetWithText(TextButton, '删除');
      expect(button.hitTestable(), findsNothing);
      await tester.drag(find.byType(QueueTaskRow), const Offset(-350, 0));
      await tester.pumpAndSettle();
      expect(deleted, 0);
      expect(button.hitTestable(), findsOneWidget);
      await tester.tap(button);
      expect(deleted, 1);
      expect(opened, 0);
      await tester.drag(find.byType(QueueSwipeDelete), const Offset(120, 0));
      await tester.pumpAndSettle();
      expect(button.hitTestable(), findsNothing);
      expect(tester.takeException(), isNull);
    }
  });

  testWidgets('trackpad horizontal scroll reveals deletion; vertical scroll does not', (tester) async {
    await show(tester, Align(alignment: Alignment.topCenter, child: QueueSwipeDelete(
      onDelete: () {}, child: QueueTaskRow(task: task, selected: false, onTap: () {}),
    )), size: const Size(390, 600));
    final point = tester.getCenter(find.byType(QueueTaskRow));
    final button = find.widgetWithText(TextButton, '删除');
    await tester.sendEventToBinding(PointerScrollEvent(position: point, scrollDelta: const Offset(0, 80)));
    await tester.pumpAndSettle();
    expect(button.hitTestable(), findsNothing);
    await tester.sendEventToBinding(PointerScrollEvent(position: point, scrollDelta: const Offset(12, 0)));
    await tester.pumpAndSettle();
    expect(button.hitTestable(), findsOneWidget);
  });

  testWidgets('a running task can reveal only a disabled delete action', (tester) async {
    await show(tester, Align(alignment: Alignment.topCenter, child: QueueSwipeDelete(
      onDelete: null, disabledReason: '请先停止任务并等待服务器确认',
      child: QueueTaskRow(task: {...task, 'state': 'running'}, selected: false, onTap: () {}),
    )), size: const Size(390, 600));
    await tester.drag(find.byType(QueueTaskRow), const Offset(-180, 0));
    await tester.pumpAndSettle();
    expect(tester.widget<TextButton>(find.widgetWithText(TextButton, '删除')).onPressed, isNull);
    expect(find.byTooltip('请先停止任务并等待服务器确认'), findsOneWidget);
  });

  testWidgets('a closed review shows a neutral archive badge', (tester) async {
    await show(tester, QueueTaskRow(
      task: {...task, 'review_closed': true},
      selected: false,
      onTap: () {},
    ));
    expect(find.text('已异常结案'), findsOneWidget);
    expect(find.byIcon(Icons.error_outline), findsNothing);
  });

  testWidgets('employee welcome works with large text on narrow screens', (tester) async {
    for (final dark in [false, true]) {
      var adds = 0, guides = 0;
      await show(tester, QueueWelcome(hasServers: false, onAdd: () => adds++, onGuide: () => guides++), size: const Size(390, 600), scale: 1.5, dark: dark);
      await tester.ensureVisible(find.text('添加服务器'));
      await tester.tap(find.text('添加服务器'));
      await tester.tap(find.text('员工接入指南'));
      expect(adds, 1);
      expect(guides, 1);
      expect(tester.takeException(), isNull);
    }
  });

  testWidgets(
    'real update survives narrow rows, long names and 1.5x text with usable actions',
    (tester) async {
      for (final width in [390.0, 560.0, 900.0]) {
        for (final scale in [1.0, 1.5]) {
          var starts = 0;
          await show(
            tester,
            Align(
              alignment: Alignment.topLeft,
              child: SizedBox(
                width: width,
                child: QueueTaskRow(
                  task: {...task, 'updated_at': '2026-10-24T20:00:00+08:00'},
                  selected: false,
                  onTap: () {},
                  action: SizedBox(
                    width: 100,
                    child: FilledButton(
                      onPressed: () => starts++,
                      child: const Text('开始'),
                    ),
                  ),
                ),
              ),
            ),
            scale: scale,
          );
          expect(find.text('更新 2026-10-24 20:00 北京时间'), findsOneWidget);
          expect(find.text('失败'), findsOneWidget);
          final row = tester.getRect(find.byType(QueueTaskRow));
          for (final item in [
            find.text('更新 2026-10-24 20:00 北京时间'),
            find.text('失败'),
            find.byType(FilledButton),
          ]) {
            final rect = tester.getRect(item);
            expect(row.contains(rect.topLeft), isTrue);
            expect(
              row.contains(rect.bottomRight - const Offset(0.01, 0.01)),
              isTrue,
            );
          }
          if (width == 900 && scale == 1) {
            expect(row.height, closeTo(64, 2));
          }
          await tester.tap(find.byType(FilledButton));
          expect(starts, 1);
          expect(tester.takeException(), isNull);
        }
      }
    },
  );

  testWidgets(
    'compact rows keep long names, textual failure and no private IDs in both themes',
    (tester) async {
      for (final dark in [false, true]) {
        var selected = 0;
        await show(
          tester,
          Align(
            alignment: Alignment.topLeft,
            child: SizedBox(
              width: 560,
              child: QueueTaskRow(
                task: task,
                selected: true,
                onTap: () => selected++,
              ),
            ),
          ),
          dark: dark,
        );
        expect(
          tester.getSize(find.byType(QueueTaskRow)).height,
          closeTo(64, 2),
        );
        expect(find.text('失败'), findsOneWidget);
        expect(find.byIcon(Icons.error_outline), findsOneWidget);
        expect(find.textContaining('private-task-id'), findsNothing);
        expect(find.textContaining('1 GPU / 80 GB'), findsOneWidget);
        await tester.tap(find.byType(QueueTaskRow));
        await tester.pump();
        expect(selected, 1);
        expect(tester.takeException(), isNull);
      }
    },
  );

  testWidgets(
    'sidebar collapses without overflow and retains settings and navigation',
    (tester) async {
      var destination = -1, settings = 0;
      await show(
        tester,
        Row(
          children: [
            QueueSidebar(
              selected: 1,
              onSelect: (i) => destination = i,
              onSettings: () => settings++,
              onMore: () {},
            ),
            const Expanded(child: SizedBox()),
          ],
        ),
      );
      expect(tester.getSize(find.byType(QueueSidebar)).width, 208);
      await tester.tap(find.text('服务器'));
      expect(destination, 2);
      await tester.tap(find.text('终端'));
      expect(destination, 3);
      await tester.tap(find.text('文件'));
      expect(destination, 4);
      await tester.tap(find.text('飞书任务'));
      expect(destination, 5);
      expect(find.text('GPU 任务'), findsOneWidget);
      await tester.tap(find.byTooltip('收起侧栏'));
      await tester.pumpAndSettle();
      expect(tester.getSize(find.byType(QueueSidebar)).width, 64);
      await tester.tap(find.byIcon(Icons.terminal_outlined));
      expect(destination, 3);
      await tester.tap(find.byIcon(Icons.folder_open));
      expect(destination, 4);
      await tester.tap(find.byIcon(Icons.settings_outlined));
      expect(settings, 1);
      expect(tester.takeException(), isNull);
      await tester.tap(find.byTooltip('展开侧栏'));
      await tester.pumpAndSettle();
      expect(find.text('GPU 任务'), findsOneWidget);
      expect(tester.takeException(), isNull);
    },
  );

  testWidgets('terminal is selected independently of more tools in a small window', (tester) async {
    for (final selected in [0, 3, 4, 5, 6]) {
      await show(tester, Row(children: [
        QueueSidebar(selected: selected, onSelect: (_) {}, onSettings: () {}, onMore: () {}),
        const Expanded(child: SizedBox()),
      ]), size: const Size(760, 600), scale: 1.5);
      for (final entry in {'总览': 0, '终端': 3, '文件': 4, '飞书任务': 5, '更多工具': 6}.entries) {
        final tile = tester.widget<ListTile>(find.ancestor(of: find.text(entry.key), matching: find.byType(ListTile)));
        expect(tile.selected, selected == entry.value);
      }
      expect(tester.takeException(), isNull);
    }
  });

  testWidgets(
    'right pane tabs, long title, log indentation and clipboard work at 416px',
    (tester) async {
      const log = 'Traceback:\n    run_step()\n        raise RuntimeError()';
      String? copied;
      tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
        SystemChannels.platform,
        (call) async {
          if (call.method == 'Clipboard.setData') {
            copied = (call.arguments as Map)['text'] as String;
          }
          return null;
        },
      );
      addTearDown(
        () => tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
          SystemChannels.platform,
          null,
        ),
      );
      var tab = 0, closed = false;
      await show(
        tester,
        Align(
          alignment: Alignment.centerRight,
          child: SizedBox(
            width: 416,
            child: StatefulBuilder(
              builder: (context, update) => QueueDetailPane(
                task: {...task, 'name': '任务失败 · 保留列表上下文'},
                tab: tab,
                onTab: (i) => update(() => tab = i),
                onClose: () => closed = true,
                child: tab == 1
                    ? const SingleChildScrollView(
                        child: QueueLogView(label: '步骤 1 · 运行日志', text: log),
                      )
                    : const Text('概览内容'),
              ),
            ),
          ),
        ),
      );
      await tester.tap(find.text('日志'));
      await tester.pumpAndSettle();
      expect(tab, 1);
      expect(find.text(log), findsOneWidget);
      await tester.tap(find.byTooltip('复制日志'));
      await tester.pump();
      expect(copied, log);
      await tester.tap(find.byTooltip('关闭详情'));
      expect(closed, true);
      expect(tester.takeException(), isNull);
    },
  );

  testWidgets(
    'detail switches states with one filled action and distinct icons',
    (tester) async {
      const id = 'GQ-0123456789abcdef';
      const nextId = 'GQ-fedcba9876543210';
      final cases =
          <
            ({
              String state,
              String? control,
              String? next,
              String? primary,
              String secondary,
              IconData icon,
            })
          >[
            (
              state: 'ready',
              control: 'withdraw',
              next: null,
              primary: '开始运行',
              secondary: '撤回草稿',
              icon: Icons.play_circle_outline,
            ),
            (
              state: 'queued',
              control: 'withdraw',
              next: null,
              primary: null,
              secondary: '移出队列',
              icon: Icons.schedule,
            ),
            (
              state: 'running',
              control: 'stop',
              next: null,
              primary: '查看实时日志',
              secondary: '停止任务',
              icon: Icons.bolt,
            ),
            (
              state: 'failed',
              control: 'close',
              next: nextId,
              primary: '前往最新待启动版本',
              secondary: '复制报错给 Agent 排查',
              icon: Icons.error_outline,
            ),
            (
              state: 'execution_unknown',
              control: 'close',
              next: null,
              primary: '确认异常结案',
              secondary: '复制报错给 Agent 排查',
              icon: Icons.warning_amber_rounded,
            ),
            (
              state: 'withdrawn',
              control: null,
              next: null,
              primary: null,
              secondary: '复制任务摘要',
              icon: Icons.cancel_outlined,
            ),
            (
              state: 'withdrawn',
              control: null,
              next: nextId,
              primary: '查看最新版本',
              secondary: '复制任务摘要',
              icon: Icons.cancel_outlined,
            ),
            (
              state: 'superseded',
              control: null,
              next: nextId,
              primary: '查看最新版本',
              secondary: '复制任务摘要',
              icon: Icons.history,
            ),
            (
              state: 'completed',
              control: null,
              next: null,
              primary: '查看结果文件',
              secondary: '删除历史记录',
              icon: Icons.check_circle_outline,
            ),
          ];
      var current = cases.first;
      QueueTaskAction? tapped;
      late StateSetter change;
      await show(
        tester,
        StatefulBuilder(
          builder: (context, update) {
            change = update;
            final record = <String, dynamic>{
              'id': id,
              'state': current.state,
              'name': '示例任务',
              if (current.control != null)
                'control_action': {'action': current.control},
              if (current.next != null) 'latest_task_id': current.next,
              if (current.state == 'failed') 'latest_ready_id': current.next,
              if (current.state == 'failed') 'failureReason': '示例报错内容' * 160,
              if (current.state == 'running')
                'progress': {
                  'source': 'training_log',
                  'step_index': 0,
                  'step': 25,
                  'total_steps': 100,
                },
            };
            return QueueDetailPane(
              task: record,
              tab: 0,
              onTab: (_) {},
              onClose: () {},
              child: ListView(
                children: [
                  QueueTaskActionCard(
                    data: QueuePresentation.taskActionCard(record),
                    actions: {
                      for (final action in QueueTaskAction.values)
                        action: () => tapped = action,
                    },
                  ),
                ],
              ),
            );
          },
        ),
        size: const Size(416, 640),
        scale: 1.5,
      );

      for (final entry in cases) {
        change(() => current = entry);
        await tester.pumpAndSettle();
        expect(find.byIcon(entry.icon), findsOneWidget, reason: entry.state);
        expect(
          find.byType(FilledButton),
          entry.primary == null ? findsNothing : findsOneWidget,
        );
        if (entry.primary case final label?) {
          final button = find.widgetWithText(FilledButton, label);
          if (entry.state == 'failed') {
            expect(button.hitTestable(), findsOneWidget);
          }
          await tester.ensureVisible(button);
          await tester.tap(button);
          expect(tapped?.label, label);
        }
        expect(
          find.widgetWithText(TextButton, entry.secondary),
          findsOneWidget,
        );
        if (entry.state == 'running') {
          expect(
            tester
                .widget<LinearProgressIndicator>(
                  find.byType(LinearProgressIndicator),
                )
                .value,
            0.25,
          );
          final stop = tester.widget<TextButton>(
            find.widgetWithText(TextButton, '停止任务'),
          );
          expect(
            stop.style?.foregroundColor?.resolve({}),
            Theme.of(
              tester.element(find.byType(QueueTaskActionCard)),
            ).colorScheme.error,
          );
        }
        if (entry.state == 'withdrawn' || entry.state == 'superseded') {
          expect(find.textContaining('Agent'), findsNothing);
        }
        expect(tester.takeException(), isNull);
      }
    },
  );

  testWidgets('detail folds preflight checks separately from the lifecycle', (
    tester,
  ) async {
    final fixture = <String, dynamic>{
      'id': 'GQ-0123456789abcdef',
      'name': '合成任务',
      'state': 'withdrawn',
      'created_at': '2026-12-04T04:00:00Z',
      'events': ['CPU 准备检查通过，等待你在网页点击开始'],
      'checks': ['代码快照已校验', '输入路径已检查', '执行入口已检查', 'GPU 兼容性将在运行时验证'],
      'control_receipts': [
        {
          'outcome': 'withdrawn',
          'at': '2026-12-04T04:16:25.499541+00:00',
          'actor': {'account': 'alice'},
        },
      ],
    };
    await show(
      tester,
      QueueTaskOverview(
        task: fixture,
        card: const QueueTaskActionCardData(conclusion: '已手动撤回'),
        tasks: [fixture],
        actions: const {},
        onOpenTask: (_) {},
      ),
      size: const Size(416, 820),
    );

    final summary = find.text('启动前检查已通过（4 项）');
    final check = find.text('GPU 兼容性将在运行时验证');
    final timeline = find.text('生命周期时间线');
    final submission = find.text('已提交任务 · 12-04 12:00');
    final receipt = find.text('撤单已确认 · 12-04 12:16');
    expect(check, findsNothing);
    expect(timeline, findsOneWidget);
    expect(find.text('CPU 准备检查已通过'), findsOneWidget);
    expect(find.textContaining('在网页点击开始'), findsNothing);
    expect(find.textContaining('alice'), findsNothing);
    expect(
      tester.getTopLeft(submission).dy,
      lessThan(tester.getTopLeft(receipt).dy),
    );

    await tester.tap(summary);
    await tester.pumpAndSettle();
    expect(check.hitTestable(), findsOneWidget);
    expect(
      tester.getTopLeft(check).dy,
      lessThan(tester.getTopLeft(timeline).dy),
    );
    await tester.tap(summary);
    await tester.pumpAndSettle();
    expect(check, findsNothing);
    expect(receipt.hitTestable(), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('overview uses one title and only offers valid version links', (
    tester,
  ) async {
    const id = 'GQ-0123456789abcdef';
    const previousId = 'GQ-fedcba9876543210';
    const latestId = 'GQ-1122334455667788';
    const title = '示例训练任务';
    String? copied, opened;
    tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
      SystemChannels.platform,
      (call) async {
        if (call.method == 'Clipboard.setData') {
          copied = (call.arguments as Map)['text'] as String;
        }
        return null;
      },
    );
    addTearDown(
      () => tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
        SystemChannels.platform,
        null,
      ),
    );

    for (final state in [
      'withdrawn',
      'superseded',
      'cancelled',
      'ready',
      'queued',
      'waiting_gpu',
    ]) {
      final record = <String, dynamic>{
        'id': id,
        'name': title,
        'description': title,
        'state': state,
        'latest_task_id': id,
        'previous_task_id': previousId,
        'request_uuid': 'request-fixture',
        'resources': {
          'type': 'GPU',
          'gpus': 2,
          'memory_gb': 24,
          'estimated_hours': 0.25,
        },
        'runtime_limit_seconds': 1200,
      };
      await show(
        tester,
        QueueDetailPane(
          task: record,
          tab: 0,
          onTab: (_) {},
          onClose: () {},
          child: QueueTaskOverview(
            task: record,
            card: QueuePresentation.taskActionCard(record),
            actions: const {},
            tasks: [
              record,
              {'id': previousId},
            ],
            onOpenTask: (item) => opened = item['id'] as String,
            onBindServer: () => fail('Unassigned task offered server binding'),
          ),
        ),
        size: const Size(416, 700),
        scale: 1.25,
      );
      expect(find.text(title), findsOneWidget, reason: state);
      for (final label in [
        '最新版本',
        '固定版本',
        '未授权',
        '原快照',
        'GPU 实例',
        '服务器',
        '工作目录',
        'SSH 终端',
        id,
      ]) {
        expect(find.textContaining(label), findsNothing, reason: state);
      }
      if (state == 'withdrawn') {
        expect(find.text('已手动撤回，未占用 GPU。'), findsOneWidget);
      }
      expect(find.text('15 分钟'), findsOneWidget);
      expect(find.text('20 分钟'), findsOneWidget);
      expect(tester.takeException(), isNull);
    }
    await tester.tap(find.text('任务号 GQ-01234567…'));
    await tester.pump();
    expect(copied, id);
    await tester.tap(find.text('上一版本'));
    expect(opened, previousId);

    for (final state in ['ready', 'superseded']) {
      final record = <String, dynamic>{
        'id': id,
        'state': state,
        'latest_task_id': latestId,
      };
      opened = null;
      await show(
        tester,
        QueueTaskOverview(
          task: record,
          card: QueuePresentation.taskActionCard(record),
          actions: const {},
          tasks: [
            record,
            {'id': latestId},
          ],
          onOpenTask: (item) => opened = item['id'] as String,
        ),
        size: const Size(416, 700),
      );
      final latest = find.textContaining('最新版本');
      expect(latest, findsOneWidget);
      await tester.tap(latest);
      expect(opened, latestId);
    }
  });

  testWidgets(
    'overview opens available tools for running and completed tasks',
    (tester) async {
      const labels = ['更改服务器', '关联服务器监控', 'SSH 终端', '工作目录 / SFTP'];
      String? opened;
      for (final (state, bound, hasDirectory) in [
        ('running', false, true),
        ('running', true, false),
        ('running', true, true),
        ('completed', true, true),
      ]) {
        final record = <String, dynamic>{
          'id': 'GQ-0123456789abcdef',
          'name': '示例训练任务',
          'state': state,
          'execution': {
            'instance_id': 'instance-fixture',
            if (hasDirectory) 'workspace': '/tmp/example-home/code',
          },
        };
        await show(
          tester,
          QueueDetailPane(
            task: record,
            tab: 0,
            onTab: (_) {},
            onClose: () {},
            child: QueueTaskOverview(
              task: record,
              card: QueuePresentation.taskActionCard(record),
              actions: const {},
              tasks: [record],
              onOpenTask: (_) {},
              serverName: bound ? '示例服务器' : null,
              onBindServer: () => opened = bound ? labels[0] : '关联服务器',
              onMonitor: () => opened = labels[1],
              onTerminal: () => opened = labels[2],
              onDirectory: () => opened = labels[3],
            ),
          ),
          size: const Size(416, 720),
          scale: 1.5,
        );
        expect(find.text('GPU 实例：instance-fixture'), findsOneWidget);
        expect(
          find.text('工作目录：/tmp/example-home/code'),
          hasDirectory ? findsOneWidget : findsNothing,
        );
        final available = bound
            ? labels.take(hasDirectory ? labels.length : labels.length - 1)
            : ['关联服务器'];
        expect(find.byType(OutlinedButton), findsNWidgets(available.length));
        for (final label in available) {
          final button = find.widgetWithText(OutlinedButton, label);
          await tester.ensureVisible(button);
          await tester.pumpAndSettle();
          await tester.tap(button);
          expect(opened, label, reason: state);
        }
        expect(tester.takeException(), isNull);
      }
    },
  );

  testWidgets('auto mode keeps a manual start and the way back to editing', (
    tester,
  ) async {
    final draft = {
      'state': 'ready',
      'control_action': {'action': 'withdraw'},
    };
    var auto = true, starts = 0;
    await show(
      tester,
      StatefulBuilder(
        builder: (context, update) => QueueTaskActionCard(
          data: QueuePresentation.taskActionCard(draft, auto: auto),
          actions: {
            QueueTaskAction.editMode: () => update(() => auto = false),
            QueueTaskAction.start: () => starts++,
          },
        ),
      ),
    );
    expect(find.textContaining('由服务器自动同意'), findsOneWidget);
    expect(find.widgetWithText(FilledButton, '开始运行'), findsOneWidget);
    await tester.tap(find.text('切回编辑模式'));
    await tester.pumpAndSettle();
    expect(starts, 0);
    await tester.tap(find.widgetWithText(FilledButton, '开始运行'));
    expect(starts, 1);
  });

  testWidgets(
    'poll rebuild preserves focus, selection and scroll and scales task rows',
    (tester) async {
      final scroll = ScrollController();
      final query = TextEditingController();
      addTearDown(scroll.dispose);
      addTearDown(query.dispose);
      var selected = 10;
      late StateSetter refresh;
      await show(
        tester,
        StatefulBuilder(
          builder: (context, update) {
            refresh = update;
            return Column(
              children: [
                TextField(controller: query),
                Expanded(
                  child: ListView.builder(
                    controller: scroll,
                    itemCount: 40,
                    itemBuilder: (context, i) => QueueTaskRow(
                      key: ValueKey(i),
                      task: {...task, 'name': '任务 $i'},
                      selected: selected == i,
                      onTap: () => update(() => selected = i),
                    ),
                  ),
                ),
              ],
            );
          },
        ),
        size: const Size(640, 800),
        scale: 1.5,
      );
      await tester.enterText(find.byType(TextField), '保留关键词');
      scroll.jumpTo(400);
      await tester.pump();
      final focus = FocusManager.instance.primaryFocus;
      final offset = scroll.offset;
      refresh(() {});
      await tester.pumpAndSettle();
      expect(query.text, '保留关键词');
      expect(FocusManager.instance.primaryFocus, same(focus));
      expect(scroll.offset, offset);
      expect(selected, 10);
      expect(tester.takeException(), isNull);
    },
  );
}
