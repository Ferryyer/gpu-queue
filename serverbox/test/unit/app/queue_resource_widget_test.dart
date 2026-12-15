import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:server_box/view/page/gpu_queue/resource.dart';

void main() {
  Map<String, dynamic> resource({int age = 10}) => {
    'id': 'fixture-instance',
    'status': 'online',
    'telemetry': {
      'at': DateTime.now().millisecondsSinceEpoch / 1000 - age,
      'gpus': [
        {
          'index': 0,
          'name': 'H100',
          'used_mb': 40960,
          'total_mb': 81920,
          'utilization': 65,
          'temperature_c': 61,
        },
        {
          'index': 1,
          'name': 'H100',
          'used_mb': 0,
          'total_mb': 81920,
          'utilization': 0,
        },
      ],
    },
  };
  Future<void> show(
    WidgetTester tester,
    Map<String, dynamic> data, {
    bool connected = true,
  }) async {
    await tester.binding.setSurfaceSize(const Size(390, 844));
    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: SingleChildScrollView(
            child: QueueResourceView(resource: data, connected: connected),
          ),
        ),
      ),
    );
  }

  testWidgets(
    'multi GPU monitor renders units, missing metrics and opt-in diagnostics at 390px',
    (tester) async {
      addTearDown(() => tester.binding.setSurfaceSize(null));
      await show(tester, resource());
      expect(find.text('GPU 0 · H100'), findsOneWidget);
      expect(find.text('GPU 1 · H100'), findsOneWidget);
      expect(find.text('65%'), findsOneWidget);
      expect(find.text('0%'), findsOneWidget);
      expect(find.text('显存已用 / 总量'), findsNWidgets(2));
      expect(find.text('40.0 / 80.0 GiB'), findsOneWidget);
      expect(find.text('温度 —'), findsOneWidget);
      expect(find.textContaining('temperature_c'), findsNothing);
      expect(tester.takeException(), isNull);
      await tester.tap(find.text('查看采样时间 / 诊断数据'));
      await tester.pumpAndSettle();
      expect(find.text('采样诊断 · 原始数据'), findsOneWidget);
      expect(find.textContaining('temperature_c'), findsOneWidget);
      await tester.tap(find.text('关闭'));
      await tester.pumpAndSettle();
      expect(find.textContaining('temperature_c'), findsNothing);
    },
  );
  testWidgets(
    'resource ownership and release intent are visible independently of live telemetry',
    (tester) async {
      addTearDown(() => tester.binding.setSurfaceSize(null));
      await show(tester, {
        ...resource(),
        'ownership': 'queue',
        'release': {'state': 'pending_interface'},
      }, connected: false);
      expect(find.text('归属：任务台申请'), findsOneWidget);
      expect(find.text('释放：释放意图已保存，等待平台回收回执'), findsOneWidget);
      await show(tester, {...resource(), 'ownership': 'member'});
      expect(find.text('归属：成员已有申请'), findsOneWidget);
      expect(find.textContaining('释放：'), findsNothing);
      await show(tester, {
        ...resource(),
        'ownership': 'queue',
        'release': {'state': 'confirmed', 'reason': '平台已确认回收该实例'},
      });
      expect(find.text('释放：平台已确认回收该实例'), findsOneWidget);
    },
  );
  testWidgets(
    'stale and disconnected monitors cannot present cached numbers as live',
    (tester) async {
      addTearDown(() => tester.binding.setSurfaceSize(null));
      for (final connected in [true, false]) {
        await show(
          tester,
          resource(age: connected ? 200 : 10),
          connected: connected,
        );
        expect(find.textContaining('上次采样 · 非实时'), findsOneWidget);
        expect(find.text('温度 —'), findsNWidgets(2));
        expect(find.text('65%'), findsNothing);
        expect(find.text('温度 61 °C'), findsNothing);
        // An empty bar would read as idle.
        expect(find.byType(LinearProgressIndicator), findsNothing);
        expect(tester.takeException(), isNull);
      }
    },
  );
}
