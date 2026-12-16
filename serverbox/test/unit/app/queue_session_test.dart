import 'dart:async';
import 'package:flutter_test/flutter_test.dart';
import 'package:server_box/core/gpu_queue/session.dart';

void main() {
  const start = '/api/tasks/GQ-0000000000000001/start';
  testWidgets('recovery waits for an in-flight write, then reads state once', (
    tester,
  ) async {
    final reply = Completer<Map<String, dynamic>>();
    final calls = <(String, Object?)>[];
    final session = QueueSession(
      identity: () => 'test-service',
      saveAuto: (_) {},
      request: (path, body, _) async {
        calls.add((path, body));
        if (body != null) return reply.future;
        return {'tasks': <Map<String, dynamic>>[]};
      },
    );
    await tester.pump();

    final body = <String, dynamic>{'revision': 1};
    final write = session.action(start, body);
    final result = expectLater(write, throwsStateError);
    session.transportChanged(available: false);
    await tester.pump(const Duration(seconds: 5));
    session.transportChanged(available: true);
    await tester.pump();
    expect(calls, [('/api/state', null), (start, body)]);

    reply.completeError(StateError('transport closed'));
    await result;
    await tester.pump();
    expect(calls, [('/api/state', null), (start, body), ('/api/state', null)]);
    expect(session.connected, isTrue);
    session.dispose();
  });
  test('diagnosis is read-only and verifies service identity', () async {
    final calls = <String>[];
    final session = QueueSession(poll: false, identity: () => 'A', saveAuto: (_) {},
      request: (path, body, connect) async {
        expect(body, isNull);
        expect(connect, QueueConnection.existing);
        calls.add(path);
        return {'service': 'gpuq', 'owner': 'employee', 'uid': 123};
      });
    addTearDown(session.dispose);
    await session.diagnose();
    expect(session.health?['owner'], 'employee');
    expect(session.diagnosticError, isNull);
    expect(calls, ['/api/health']);
  });
  testWidgets('background poll reconnects and refreshes a failed diagnosis',
      (tester) async {
    var networkAvailable = false;
    var sshConnected = false;
    final calls = <(String, Object?, QueueConnection)>[];
    final session = QueueSession(identity: () => 'A', saveAuto: (_) {},
      request: (path, body, connection) async {
        calls.add((path, body, connection));
        if (!sshConnected && connection == QueueConnection.automatic) {
          sshConnected = networkAvailable;
        }
        if (!sshConnected) throw StateError('SSH disconnected');
        return path == '/api/health'
            ? {'service': 'gpuq', 'owner': 'employee', 'uid': 123}
            : {'tasks': [], 'heartbeat': {'at': 'fresh'}};
      });
    try {
      await tester.pump();
      await session.diagnose();
      expect(session.connected, isFalse);
      expect(session.diagnosticError, contains('SSH disconnected'));
      networkAvailable = true;
      await tester.pump(const Duration(seconds: 5));
      expect(session.connected, isTrue, reason: session.error);
      expect(session.snapshot['heartbeat']['at'], 'fresh');
      expect(session.error, isNull);
      expect(session.diagnosticError, isNull);
      expect(session.health?['owner'], 'employee');
      expect(calls, [
        ('/api/state', null, QueueConnection.automatic),
        ('/api/health', null, QueueConnection.existing),
        ('/api/state', null, QueueConnection.automatic),
        ('/api/health', null, QueueConnection.existing),
      ]);
    } finally {
      session.dispose();
    }
  });

  test('manual recheck reconnects and refreshes scheduler state', () async {
    final calls = <(String, QueueConnection)>[];
    final session = QueueSession(poll: false, identity: () => 'A', saveAuto: (_) {},
      request: (path, body, connection) async {
        expect(body, isNull);
        calls.add((path, connection));
        return path == '/api/state'
            ? {'tasks': [], 'heartbeat': {'at': 'fresh'}}
            : {'service': 'gpuq', 'owner': 'employee', 'uid': 123};
      });
    addTearDown(session.dispose);
    await session.diagnose(connect: true);
    expect(session.snapshot['heartbeat']['at'], 'fresh');
    expect(session.health?['owner'], 'employee');
    expect(calls, [
      ('/api/state', QueueConnection.interactive),
      ('/api/health', QueueConnection.existing),
    ]);
  });

  test('invalid snapshots are rejected and old identities are hidden', () async {
    var identity = 'A';
    var data = <String, dynamic>{'tasks': [{'id': 'A-task'}]};
    final session = QueueSession(poll: false, identity: () => identity,
      saveAuto: (_) {}, request: (_, _, _) async => data);
    addTearDown(session.dispose);
    await session.refresh();
    expect(session.tasks.single['id'], 'A-task');
    identity = 'B';
    expect(session.tasks, isEmpty);
    data = {'tasks': 'invalid'};
    await session.refresh();
    expect(session.connected, isFalse);
    expect(session.tasks, isEmpty);
    expect(session.error, contains('不兼容'));
  });
  test(
    'mode changes, poll and reconnect never post task authorization',
    () async {
      final calls = <String>[];
      final session = QueueSession(
        poll: false,
        identity: () => 'A',
        saveAuto: (_) {},
        request: (path, body, connect) async {
          calls.add('$path:${body == null}');
          return {'tasks': []};
        },
      );
      addTearDown(session.dispose);
      session.setAuto(true);
      session.setAuto(false);
      await session.refresh();
      await session.refresh(connect: true);
      expect(calls, ['/api/state:true', '/api/state:true']);
    },
  );
  test(
    'Auto rejects reorder and new versions while retaining start and Stop',
    () async {
      final calls = <String>[];
      final session = QueueSession(
        poll: false,
        identity: () => 'A',
        autoFor: 'A',
        saveAuto: (_) {},
        request: (path, body, connect) async {
          calls.add(path);
          return {'tasks': []};
        },
      );
      addTearDown(session.dispose);
      await session.refresh();
      await session.action(start, {'digest': 'version'});
      await expectLater(
        session.action('/api/queue/reorder', {}),
        throwsStateError,
      );
      for (final operation in ['revise', 'retry']) {
        await expectLater(
          session.action(start.replaceAll('start', operation), {'digest': 'version'}),
          throwsStateError,
        );
      }
      await session.action(start.replaceAll('start', 'stop'), {
        'digest': 'version',
      });
      expect(calls, ['/api/state', start, start.replaceAll('start', 'stop')]);
    },
  );
  group('Auto mode approval', () {
    // A service that approves what it is asked to, newest task first.
    late List<Map<String, dynamic>> tasks;
    late List<(String, Object?)> starts;
    late List<String> saved;
    late String destination;
    late bool lost;
    QueueSession open({String autoFor = ''}) {
      final session = QueueSession(
        poll: false,
        identity: () => destination,
        autoFor: autoFor,
        saveAuto: saved.add,
        request: (path, body, _) async {
          if (body != null) {
            starts.add((path, body['digest']));
            if (lost) throw TimeoutException('lost acknowledgement');
            final id = path.split('/')[3];
            tasks = [
              for (final task in tasks)
                task['id'] == id
                    ? {...task, 'state': 'queued', 'approved_at': 'now'}
                    : task,
            ];
          }
          return {'tasks': tasks};
        },
      );
      addTearDown(session.dispose);
      return session;
    }

    Map<String, dynamic> ready(String id, String at) => {
      'id': id, 'state': 'ready', 'digest': 'd-$id', 'created_at': at,
    };
    setUp(() {
      tasks = [
        ready('new', '2026-12-02'),
        ready('old', '2026-12-01'),
        {...ready('replaced', '2026-11-30'), 'successor_task_id': 'new'},
        {...ready('running', '2026-11-29'), 'state': 'running'},
      ];
      starts = [];
      saved = [];
      destination = 'A';
      lost = false;
    });

    test('off by default, then starts each ready version once', () async {
      final session = open();
      await session.refresh();
      await pumpEventQueue();
      expect(starts, isEmpty);

      session.setAuto(true);
      await pumpEventQueue();
      expect(starts, [
        ('/api/tasks/old/start', 'd-old'),
        ('/api/tasks/new/start', 'd-new'),
      ]);
      expect(saved, ['A']);

      tasks = [ready('later', '2026-12-03'), ...tasks];
      await session.refresh();
      await pumpEventQueue();
      expect(starts.last, ('/api/tasks/later/start', 'd-later'));
      expect(starts, hasLength(3));

      session.setAuto(false);
      tasks = [ready('manual', '2026-12-04'), ...tasks];
      await session.refresh();
      await pumpEventQueue();
      expect(starts, hasLength(3));
      expect(saved, ['A', '']);
    });

    test('a lost reply is not replayed', () async {
      tasks = [ready('only', '2026-12-01')];
      lost = true;
      final session = open(autoFor: 'A');
      for (var i = 0; i < 3; i++) {
        await session.refresh();
        await pumpEventQueue();
      }
      expect(starts, hasLength(1));
      expect(session.awaitingStart, hasLength(1));
    });

    test('does not carry over to another service', () async {
      final session = open(autoFor: 'A');
      destination = 'B';
      await session.refresh();
      await pumpEventQueue();
      expect(session.auto, isFalse);
      expect(starts, isEmpty);
    });
  });
  test('uncertain POST outcome is never replayed after reconnect', () async {
    final calls = <String>[];
    final session = QueueSession(
      poll: false,
      identity: () => 'A',
      saveAuto: (_) {},
      request: (path, body, connect) async {
        calls.add(path);
        if (body != null) throw TimeoutException('lost acknowledgement');
        return {'tasks': []};
      },
    );
    addTearDown(session.dispose);
    await session.refresh();
    await expectLater(
      session.action(start, {'digest': 'version'}),
      throwsA(isA<TimeoutException>()),
    );
    expect(session.connected, isFalse);
    await session.refresh(connect: true);
    await session.refresh();
    expect(calls.where((path) => path == start).length, 1);
  });
  test('editing destination invalidates actions until a new read', () async {
    var destination = 'A';
    var posts = 0;
    final session = QueueSession(
      poll: false,
      identity: () => destination,
      saveAuto: (_) {},
      request: (path, body, connect) async {
        if (body != null) posts++;
        return {'tasks': []};
      },
    );
    addTearDown(session.dispose);
    await session.refresh();
    destination = 'B';
    await expectLater(
      session.action(start, {'digest': 'version'}),
      throwsStateError,
    );
    expect(posts, 0);
    await session.refresh();
    await session.action(start, {'digest': 'version'});
    expect(posts, 1);
  });
  test(
    'late response from previous host cannot replace current snapshot',
    () async {
      var destination = 'A';
      final response = Completer<Map<String, dynamic>>();
      final session = QueueSession(
        poll: false,
        identity: () => destination,
        saveAuto: (_) {},
        request: (path, body, connect) => response.future,
      );
      addTearDown(session.dispose);
      final loading = session.refresh();
      destination = 'B';
      response.complete({
        'tasks': [
          {'id': 'old-host'},
        ],
      });
      await loading;
      expect(session.tasks, isEmpty);
      expect(session.connected, isFalse);
    },
  );
  test(
    'failed refresh retains history and marks service unavailable',
    () async {
      var fail = false;
      final session = QueueSession(
        poll: false,
        identity: () => 'A',
        saveAuto: (_) {},
        request: (path, body, connect) async {
          if (fail) throw StateError('permission denied');
          return {
            'tasks': [
              {'id': 'task'},
            ],
          };
        },
      );
      addTearDown(session.dispose);
      await session.refresh();
      fail = true;
      await session.refresh();
      expect(session.tasks.single['id'], 'task');
      expect(session.connected, isFalse);
      expect(session.error, contains('permission denied'));
    },
  );
}
