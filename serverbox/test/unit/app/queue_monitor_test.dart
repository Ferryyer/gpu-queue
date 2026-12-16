import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:server_box/core/gpu_queue/monitor.dart';
import 'package:server_box/core/gpu_queue/session.dart';
import 'package:server_box/core/utils/gpu_queue_theme.dart';
import 'package:server_box/view/page/gpu_queue/monitor.dart';
import 'package:server_box/view/page/gpu_queue/resource.dart';
import 'package:server_box/view/page/gpu_queue/workspace.dart';

void main() {
  final base = DateTime.fromMillisecondsSinceEpoch(1800000000000);
  Map<String, dynamic> resource(
    DateTime at, {
    String id = 'a',
    String status = 'online',
    List<num?> utilization = const [40, 60],
    num? used = 20480,
  }) => {
    'id': id,
    'status': status,
    'ownership': 'queue',
    'telemetry': {
      'at': at.millisecondsSinceEpoch / 1000,
      'gpus': [
        for (final (index, value) in utilization.indexed)
          {
            'index': index,
            'name': 'H100',
            'utilization': value,
            'used_mb': used,
            'total_mb': 81920,
          },
      ],
    },
  };

  test('usage covers the same live cards or stays unknown', () {
    QueueGpuUsage of(List<Map<String, dynamic>> list, {bool connected = true}) =>
        QueueGpuUsage.of(list, base, connected: connected);
    final live = of([
      resource(base),
      resource(base, id: 'b', status: 'unknown', utilization: [100]),
    ]);
    expect((live.count, live.utilization), (2, 50));
    expect(live.memoryFraction, 0.25);
    expect(of([resource(base)], connected: false).count, 0);
    expect(of([resource(base, utilization: [40, null])]).utilization, isNull);
    expect(of([resource(base, used: null)]).usedMb, isNull);
    expect(of([resource(base, used: 90000)]).memoryFraction, isNull);
  });

  test('history adds one point per real sample and forgets old instances', () {
    final history = QueueMonitorHistory();
    void poll(int second, int sampled, {bool connected = true}) =>
        history.update(
          [resource(base.add(Duration(seconds: sampled)))],
          base.add(Duration(seconds: second)),
          connected: connected,
        );
    poll(0, 0);
    poll(5, 0);
    poll(40, 38);
    poll(45, 44, connected: false);
    expect(history.of('a').length, 2);
    poll(1810, 1800);
    expect(history.of('a').length, 2, reason: 'the first point left the window');
    history.update([], base, connected: true);
    expect(history.of('a'), isEmpty);
  });

  test('export nulls every stale reading', () {
    final stale = resource(base.subtract(const Duration(seconds: 181)));
    final data = QueueMonitorHistory().export([stale], base, connected: true);
    final exported = (data['resources'] as List).single as Map;
    expect(exported['fresh'], isFalse);
    expect((exported['gpus'] as List).first['utilization'], isNull);
    expect((exported['gpus'] as List).first['name'], 'H100');
  });

  test('another service never continues the previous trend', () async {
    var identity = 'first';
    final session = QueueSession(
      request: (_, _, _) async => {
        'revision': 1,
        'tasks': <Map<String, dynamic>>[],
        'heartbeat': {
          'resources': [resource(DateTime.now(), id: 'same')],
        },
      },
      identity: () => identity,
      saveAuto: (_) {},
      poll: false,
    );
    addTearDown(session.dispose);
    await session.refresh();
    await Future<void>.delayed(const Duration(milliseconds: 5));
    await session.refresh();
    expect(session.history.of('same').length, 2);
    identity = 'second';
    await session.refresh();
    expect(session.history.of('same').length, 1);
  });

  Future<void> show(
    WidgetTester tester,
    Widget body,
    Size size, {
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
  }

  testWidgets('summary filters, toggles and opens the monitor at any width', (
    tester,
  ) async {
    for (final size in [const Size(390, 600), const Size(1100, 600)]) {
      var filter = 'all', opened = 0;
      await show(
        tester,
        StatefulBuilder(
          builder: (context, update) => Align(
            alignment: Alignment.topCenter,
            child: QueueSummaryBar(
              tasks: const [
                {'state': 'ready'},
                {'state': 'waiting_gpu'},
                {'state': 'execution_unknown'},
              ],
              filter: filter,
              onFilter: (value) => update(() => filter = value),
              usage: QueueGpuUsage.of(
                [resource(base)],
                base,
                connected: true,
              ),
              onMonitor: () => opened++,
            ),
          ),
        ),
        size,
        scale: 1.5,
        dark: size.width < 500,
      );
      expect(tester.takeException(), isNull);
      expect(find.text('50%'), findsOneWidget);
      expect(find.text('40.0 / 160.0 GiB'), findsOneWidget);
      await tester.tap(find.text('需要处理'));
      await tester.pump();
      expect(filter, 'failed');
      await tester.tap(find.text('需要处理'));
      await tester.pump();
      expect(filter, 'all');
      await tester.tap(find.text('显存'));
      expect(opened, 1);
    }
  });

  testWidgets('authorization notice offers its command, other errors do not', (
    tester,
  ) async {
    String? copied;
    tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
      SystemChannels.platform,
      (call) async {
        if (call.method == 'Clipboard.setData') copied = call.arguments['text'];
        return null;
      },
    );
    await show(
      tester,
      const QueueServiceNotice(
        heartbeat: {
          'feishu_auth': {'state': 'blocked', 'message': '登录已过期'},
        },
      ),
      const Size(390, 600),
      scale: 1.5,
    );
    expect(tester.takeException(), isNull);
    await tester.tap(find.text('复制命令'));
    expect(copied, 'gpuq auth');
    await show(
      tester,
      const QueueServiceNotice(heartbeat: {'error': '平台超时'}),
      const Size(390, 600),
    );
    expect(find.text('平台超时'), findsOneWidget);
    expect(find.text('复制命令'), findsNothing);
    await show(
      tester,
      const QueueServiceNotice(heartbeat: {'error': null}),
      const Size(390, 600),
    );
    expect(find.byType(QueuePanel), findsNothing);
  });

  testWidgets('monitor shows live cards first, folds old ones and exports', (
    tester,
  ) async {
    Map<String, dynamic>? exported;
    final session = QueueSession(
      request: (_, _, _) async => {
        'revision': 1,
        'tasks': <Map<String, dynamic>>[],
        'heartbeat': {
          'resources': [
            resource(DateTime(2026), id: 'old', status: 'unknown'),
            resource(DateTime.now(), id: 'live'),
          ],
        },
      },
      identity: () => 'fixture',
      saveAuto: (_) {},
      poll: false,
    );
    addTearDown(session.dispose);
    await session.refresh();
    await show(
      tester,
      QueueMonitorPage(
        queue: session,
        onExport: (data) async => exported = data,
      ),
      const Size(390, 844),
      scale: 1.5,
    );
    expect(tester.takeException(), isNull);
    expect(find.textContaining('live'), findsOneWidget);
    expect(find.textContaining('old'), findsNothing);
    await tester.tap(find.text('导出 JSON'));
    expect((exported!['resources'] as List).length, 2);
    await tester.scrollUntilVisible(find.text('已关闭与待核查实例（1）'), 200,
        scrollable: find.byType(Scrollable).first);
    await tester.tap(find.text('已关闭与待核查实例（1）'));
    await tester.pumpAndSettle();
    expect(find.textContaining('old'), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('trend reads out the sample nearest to the pointer', (
    tester,
  ) async {
    double at(int minutes) =>
        base.subtract(Duration(minutes: minutes)).millisecondsSinceEpoch / 1000;
    await show(
      tester,
      QueueUsageTrend(
        now: base,
        samples: [
          (at: at(20), utilization: 10),
          (at: at(10), utilization: 80),
          (at: at(0), utilization: 35),
        ],
      ),
      const Size(600, 300),
    );
    expect(find.text('35% · 刚刚'), findsOneWidget);
    await tester.tapAt(const Offset(390, 60));
    await tester.pump();
    expect(find.text('80% · 10 分钟前'), findsOneWidget);
  });

  testWidgets('a log follows its end but never moves a reader', (tester) async {
    Future<void> log(String text) async {
      await show(
        tester,
        ListView(children: [QueueLogView(label: '步骤日志', text: text)]),
        const Size(600, 500),
      );
      await tester.pump();
    }

    ScrollPosition position() => tester
        .widget<Scrollbar>(find.byType(Scrollbar))
        .controller!
        .position;
    final lines = [for (var i = 0; i < 80; i++) 'line $i'];
    await log(lines.join('\n'));
    expect(position().pixels, position().maxScrollExtent);
    lines.add('line 80');
    await log(lines.join('\n'));
    expect(position().pixels, position().maxScrollExtent);

    position().jumpTo(200);
    lines.add('line 81');
    await log(lines.join('\n'));
    expect(position().pixels, 200);
    await log(lines.skip(40).join('\n'));
    expect(position().pixels, 200);
    expect(find.text('步骤日志 · 旧片段'), findsOneWidget);
    await tester.tap(find.byTooltip('查看最新'));
    await tester.pumpAndSettle();
    expect(find.text('步骤日志'), findsOneWidget);
    expect(position().pixels, position().maxScrollExtent);
  });

  testWidgets('each step opens its own log', (tester) async {
    int? opened;
    await show(
      tester,
      QueueStepList(
        task: const {
          'state': 'failed',
          'stage': 1,
          'steps': ['训练', '评测', '导出'],
          'step_records': [
            {'state': 'completed'},
            {'state': 'failed'},
          ],
        },
        onStep: (step) => opened = step,
      ),
      const Size(320, 500),
      scale: 1.5,
    );
    expect(find.text('1 / 3 已完成'), findsOneWidget);
    expect(find.text('未执行'), findsOneWidget);
    await tester.tap(find.text('评测'));
    expect(opened, 1);
    expect(tester.takeException(), isNull);
  });
}
