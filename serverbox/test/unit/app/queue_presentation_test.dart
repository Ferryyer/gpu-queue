import 'package:flutter_test/flutter_test.dart';
import 'package:server_box/core/gpu_queue/presentation.dart';

void main() {
  final now = DateTime.utc(2026, 10, 24, 12);
  test('timeline normalizes preparation events for old and new tasks', () {
    for (final event in [
      'CPU 准备检查通过，等待你在网页点击开始',
      'CPU 准备检查通过，等待本人启动授权',
      'CPU 准备检查已通过',
      '准备检查已通过，等待点击开始',
    ]) {
      for (final state in [
        'ready',
        'running',
        'withdrawn',
        'completed',
        'failed',
      ]) {
        final rows = QueuePresentation.timeline({
          'state': state,
          'events': [event],
        });
        expect(
          rows.first.label,
          state == 'ready' ? '准备检查已通过，等待点击开始' : 'CPU 准备检查已通过',
          reason: '$state / $event',
        );
      }
    }
  });

  test(
    'timeline orders receipts by recorded time with compact Beijing dates',
    () {
      final rows = QueuePresentation.timeline({
        'state': 'stopped',
        'created_at': '2026-12-03T16:00:00Z',
        'approved_at': '2026-12-04T04:10:00Z',
        'claimed_at': '2026-12-04T04:12:00Z',
        'step_records': [
          {'started_at': '2026-12-04T04:13:00Z'},
        ],
        'stopped_at': '2026-12-04T04:17:00Z',
        'events': ['CPU 准备检查通过，等待你在网页点击开始', '你在网页点击了开始，授权执行这一版完整流程'],
        'control_receipts': [
          {'outcome': 'review_closed', 'at': '2026-12-04T04:18:00Z'},
          {
            'outcome': 'stop_requested',
            'at': '2026-12-04T04:16:25.499541+00:00',
            'actor': {'account': 'alice'},
            'evidence': '合成回执',
          },
        ],
      });
      expect(rows.map((row) => row.label), [
        '已提交任务',
        'CPU 准备检查已通过',
        '已确认启动授权',
        '正在派发任务',
        '任务已开始运行',
        '已记录停止请求',
        '已证实终止',
        '已异常结案',
      ]);
      expect(rows[5].detail, '合成回执');
      expect(QueuePresentation.detailTime(rows[5].at!), '12-04 12:16');
      expect(QueuePresentation.detailTime(rows.first.at!), '12-04 00:00');
    },
  );

  test('task update time uses real timestamps with a single Beijing format', () {
    final seconds = now.millisecondsSinceEpoch / 1000;
    for (final value in [
      seconds,
      '2026-10-24T12:00:00Z',
      '2026-10-24T20:00:00+08:00',
      '2026-10-24T05:00:00-0700',
    ]) {
      final task = <String, dynamic>{'updated_at': value};
      expect(QueuePresentation.taskUpdated(task), '更新 2026-10-24 20:00 北京时间');
      expect(QueuePresentation.taskSortTime(task), now);
    }
    expect(
      QueuePresentation.taskSortTime({'updated_at': seconds + 1}),
      now.add(const Duration(seconds: 1)),
    );
  });
  test('legacy tasks label creation honestly instead of inventing update time', () {
    for (final value in [
      null,
      '',
      'invalid',
      '2026-10-24T12:00:00',
      -1,
      0,
      double.nan,
      double.infinity,
      8640000000001,
      {},
      true,
    ]) {
      final task = <String, dynamic>{
        'updated_at': value,
        'created_at': '2026-10-24T12:00:00Z',
      };
      expect(QueuePresentation.taskUpdated(task), '提交 2026-10-24 20:00 北京时间');
      expect(QueuePresentation.taskSortTime(task), now);
    }
    expect(QueuePresentation.taskSortTime({}), isNull);
  });
  Map<String, dynamic> resource({double age = 35, String status = 'online'}) =>
      {
        'status': status,
        'telemetry': {
          'at': now.millisecondsSinceEpoch / 1000 - age,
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
  test('request and version are available before allocation', () {
    final task = <String, dynamic>{
      'resources': {'gpus': 1, 'memory_gb': 2},
      'version': 'abc123',
    };
    expect(QueuePresentation.requirements(task), '申请 GPU：1 张 GPU · 每卡显存：2 GB');
    expect(QueuePresentation.version(task), 'abc123');
  });
  test('closed reviews move to history and can be cleaned up', () {
    for (final state in ['interrupted', 'stopped', 'failed']) {
      final task = <String, dynamic>{'state': state, 'review_closed': true};
      expect(QueuePresentation.matches(task, 'failed'), isFalse);
      expect(QueuePresentation.matches(task, 'history'), isTrue);
      expect(QueuePresentation.canCleanup(task), isTrue);
      expect(QueuePresentation.taskLabel(task), '已异常结案');
    }
    final failed = <String, dynamic>{'state': 'failed'};
    expect(QueuePresentation.matches(failed, 'failed'), isTrue);
    expect(QueuePresentation.canCleanup(failed), isFalse);
  });
  test('superseded and withdrawn drafts appear in history only', () {
    for (final entry in {'superseded': '已被替代', 'withdrawn': '已撤回'}.entries) {
      final task = <String, dynamic>{'state': entry.key};
      expect(QueuePresentation.taskStatus(entry.key), entry.value);
      expect(QueuePresentation.matches(task, 'history'), isTrue);
      expect(QueuePresentation.matches(task, 'ready'), isFalse);
      expect(QueuePresentation.matches(task, 'waiting'), isFalse);
    }
  });
  test('resource status keeps unknown, sampling and closed apart', () {
    expect(QueuePresentation.resourceStatus({'status': 'unknown'}), '采样连接待核查');
    expect(QueuePresentation.resourceStatus({'status': 'unknown', 'monitor': {'state': 'sampling'}}), '正在重新采样');
    expect(QueuePresentation.resourceStatus({'status': 'closed', 'monitor': {'state': 'sampling'}}), '已记录关闭');
  });
  test('missing requirements are never presented as zero', () {
    for (final resources in [
      null,
      {},
      {'gpus': 0, 'memory_gb': -1},
      {'gpus': double.nan},
    ]) {
      expect(
        QueuePresentation.requirements({'resources': resources}),
        '申请 GPU：未提供 · 每卡显存：未提供',
      );
    }
    expect(
      QueuePresentation.requirements({
        'resources': {'gpus': 2},
        'memory': 2.5,
      }),
      contains('每卡显存：2.5 GB'),
    );
    expect(QueuePresentation.version({}), '未提供');
  });
  test(
    'multi GPU uses GiB and preserves real zero; missing measurements use dash',
    () {
      final readings = QueuePresentation.gpus(resource(), now, connected: true);
      expect(readings.length, 2);
      expect(readings.first.title, 'GPU 0 · H100');
      expect(readings.first.utilization, '65%');
      expect(readings.first.memory, '40.0 / 80.0 GiB');
      expect(readings.first.temperature, '61 °C');
      expect(readings.last.utilization, '0%');
      expect(readings.last.memory, '0.0 / 80.0 GiB');
      expect(readings.last.temperature, '—');
    },
  );
  test(
    'expired, offline, disconnected and future samples suppress every metric',
    () {
      for (final input in [
        resource(age: 181),
        resource(status: 'closed'),
        resource(age: -6),
      ]) {
        final gpu = QueuePresentation.gpus(input, now, connected: true).first;
        expect(gpu.utilization, '—');
        expect(gpu.memory, '— / — GiB');
        expect(gpu.temperature, '—');
      }
      expect(
        QueuePresentation.gpus(
          resource(),
          now,
          connected: false,
        ).first.utilization,
        '—',
      );
      expect(QueuePresentation.gpus({}, now, connected: true), isEmpty);
    },
  );
  test('sample age is readable and absolute time is available separately', () {
    expect(QueuePresentation.sampleAge(resource(), now), '35 秒前采样');
    expect(QueuePresentation.sampleAge(resource(age: 120), now), '2 分钟前采样');
    expect(QueuePresentation.sampleAge(resource(age: -6), now), '采样时间异常');
    expect(QueuePresentation.sampleAge({}, now), '尚未采样');
    expect(
      QueuePresentation.sampleTime({
        'telemetry': {'at': double.infinity},
      }),
      isNull,
    );
    expect(
      QueuePresentation.sampleAbsolute(resource()),
      startsWith('2026-10-24'),
    );
  });
  test('live legacy 4090 shape uses step activity and no invented VRAM', () {
    final task = <String, dynamic>{
      'created_at': '2026-10-24T12:00:00Z',
      'resources': {'type': '4090联网', 'gpus': 1, 'memory_gb': null},
      'step_records': [{'finished_at': now.millisecondsSinceEpoch / 1000 + 60}],
    };
    expect(QueuePresentation.taskUpdated(task), '活动 2026-10-24 20:01 北京时间');
    expect(QueuePresentation.compactRequirements(task), '4090联网 · 1 GPU · 显存未指定');
    expect(QueuePresentation.matches({'state': 'execution_unknown'}, 'failed'), isTrue);
    expect(QueuePresentation.matches({'state': 'waiting_gpu'}, 'waiting'), isTrue);
    expect(QueuePresentation.nextAction({'state': 'completed'}), contains('平台回执'));
    expect(QueuePresentation.handoff({...task, 'id': 'GQ-test', 'log': 'secret', 'execution': {'workspace': '/private'}}), isNot(contains('/private')));
  });
  test('a step is only settled by its own receipt', () {
    List<QueueStepState> steps(Map<String, dynamic> task) => [
      for (var i = 0; i < 3; i++) QueuePresentation.stepState(task, i),
    ];
    const done = QueueStepState.done, unknown = QueueStepState.unknown,
        skipped = QueueStepState.skipped;
    final first = {'state': 'completed'};
    expect(steps({'state': 'completed'}), [done, done, done]);
    expect(steps({'state': 'running', 'stage': 1, 'step_records': [first]}),
        [done, QueueStepState.current, QueueStepState.pending]);
    expect(steps({'state': 'failed', 'stage': 1, 'step_records': [first]}),
        [done, QueueStepState.failed, skipped]);
    expect(steps({'state': 'failed', 'stage': 1}),
        [unknown, QueueStepState.failed, skipped]);
    expect(steps({'state': 'failed'}), [unknown, unknown, unknown]);
    expect(steps({'state': 'execution_unknown', 'stage': 1, 'step_records': [first]}),
        [done, unknown, unknown]);
    expect(steps({'state': 'stopping', 'stage': 1, 'step_records': [first]}),
        [done, QueueStepState.stopping, unknown]);
    expect(steps({'state': 'stopped', 'stage': 1, 'step_records': [first, {'state': 'running'}]}),
        [done, QueueStepState.stopped, skipped]);
    expect(steps({'state': 'superseded'}), [skipped, skipped, skipped]);
    expect(steps({'state': 'ready', 'stage': 0}), everyElement(QueueStepState.pending));
  });
  test('service notices and queue receipts never claim an unproven dispatch', () {
    expect(QueuePresentation.serviceNotice(null), isNull);
    expect(QueuePresentation.serviceNotice({'feishu_auth': {'state': 'ready'}}), isNull);
    final auth = QueuePresentation.serviceNotice({
      'error': 'other', 'feishu_auth': {'state': 'blocked', 'message': '登录已过期'},
    })!;
    expect(auth.auth, isTrue);
    expect(auth.detail, startsWith('登录已过期'));
    expect(QueuePresentation.serviceNotice({'error': '平台超时'})!.auth, isFalse);

    final task = <String, dynamic>{'state': 'waiting_gpu', 'request_uuid': 'r'};
    Map<String, dynamic> heartbeat(String phase) => {'resources': [{'id': 'r', 'recorded_phase': phase}]};
    expect(QueuePresentation.queueReceipt({'state': 'queued'}, null), '尚未申请资源 · 尚未投放计算');
    expect(QueuePresentation.queueReceipt(task, heartbeat('submitted')), '资源申请已提交 · 尚未投放计算');
    expect(QueuePresentation.queueReceipt({...task, 'claimed_at': 1}, heartbeat('submission_unknown')),
        '资源申请回执待核查 · 投放回执待核查');
    expect(QueuePresentation.queueReceipt({'state': 'running'}, null), isNull);
  });

  test('automatic resume states its limit, its use and how it ended', () {
    Map<String, dynamic> task(String state, [Map<String, Object?> resume = const {}]) => {
      'id': 'GQ-0123456789abcdef',
      'state': state,
      if (state != 'ready') 'approved_at': '2026-12-16T00:00:00Z',
      'control_action': {'action': 'stop'},
      'resume': {
        'segment': 2, 'max_attempts': 5, 'expires_days': 7,
        'expires_at': null, 'stopped_at': null, 'result': null, ...resume,
      },
    };
    List<QueueTaskAction> actions(Map<String, dynamic> task) =>
        QueuePresentation.taskActionCard(task).secondary;
    String? evidence(Map<String, dynamic> task) =>
        QueuePresentation.resumeEvidence(task);

    expect(evidence({'state': 'running'}), isNull);
    expect(evidence(task('ready', {'segment': 1})), contains('最多 5 次，7 天内有效'));
    expect(evidence(task('running')), contains('第 2 段 · 还可自动续跑 4 次'));
    expect(actions(task('running')), contains(QueueTaskAction.stopResume));
    expect(
      QueuePresentation.taskActionCard(task('execution_unknown')).detail,
      contains('无需操作'),
    );
    final stopped = task('running', {'stopped_at': '2026-12-16T00:00:00Z'});
    expect(evidence(stopped), contains('已由你停止'));
    expect(actions(stopped), isNot(contains(QueueTaskAction.stopResume)));
    expect(evidence(task('running', {'segment': 6})), contains('还可自动续跑 0 次'));
    final resumed = {
      ...task('interrupted', {'result': {'state': 'resumed', 'reason': 'x'}}),
      'review_closed': true,
      'latest_task_id': 'GQ-fedcba9876543210',
    };
    final card = QueuePresentation.taskActionCard(resumed);
    expect(card.conclusion, contains('自动续跑'));
    expect(card.primary, QueueTaskAction.latest);
    expect(card.versionId, 'GQ-fedcba9876543210');
    expect(
      evidence(task('interrupted', {
        'result': {'state': 'stopped', 'reason': '达到上限'},
      })),
      '自动续跑已停止：达到上限',
    );
  });

  test('the action card uses only the control offered by the server', () {
    const id = 'GQ-0123456789abcdef';
    const nextId = 'GQ-fedcba9876543210';
    QueueTaskActionCardData card(
      String state, {
      String? control,
      String? latest,
      String? ready,
      bool auto = false,
    }) => QueuePresentation.taskActionCard(
      {
        'id': id,
        'state': state,
        if (control != null) 'control_action': {'action': control},
      'latest_task_id': latest,
      'latest_ready_id': ready,
      },
      auto: auto,
      queueRank: state == 'queued' ? 2 : null,
    );

    expect(card('ready').primary, QueueTaskAction.start);
    expect(card('ready').secondary, isEmpty);
    final manual = card('ready', control: 'withdraw', auto: true);
    expect(manual.primary, QueueTaskAction.start);
    expect(manual.secondary, [
      QueueTaskAction.editMode,
      QueueTaskAction.withdrawDraft,
    ]);
    final queued = card('queued', control: 'withdraw');
    expect(queued.conclusion, contains('第 2 位'));
    expect(queued.primary, isNull);
    expect(queued.secondary, [
      QueueTaskAction.removeFromQueue,
      QueueTaskAction.moveUp,
      QueueTaskAction.moveDown,
    ]);
    for (final state in ['waiting_gpu', 'checking_resources']) {
      expect(card(state, control: 'withdraw').secondary, [
        QueueTaskAction.removeFromQueue,
      ]);
    }
    expect(card('dispatching', control: 'stop').secondary, [
      QueueTaskAction.stop,
    ]);
    for (final state in ['starting', 'running', 'stopping']) {
      expect(card(state).primary, QueueTaskAction.logs);
    }
    expect(card('running', control: 'stop').secondary, [QueueTaskAction.stop]);
    expect(card('stopping', control: 'close').secondary, [
      QueueTaskAction.close,
    ]);
    for (final state in [
      'failed',
      'interrupted',
      'execution_unknown',
      'blocked',
    ]) {
      expect(card(state).primary, isNull);
      expect(card(state).secondary, [QueueTaskAction.copyError]);
      final close = card(state, control: 'close');
      expect(close.primary, QueueTaskAction.close);
      expect(close.secondary, [QueueTaskAction.copyError]);
      final retry = card(state, control: 'close', ready: nextId, latest: id);
      expect(retry.primary, QueueTaskAction.latestReady);
      expect(retry.versionId, nextId);
      expect(retry.secondary, [
        QueueTaskAction.copyError,
        QueueTaskAction.close,
      ]);
    }
    expect(
      card('execution_unknown', control: 'stop').detail,
      contains('可能仍占用 GPU'),
    );
    expect(
      card('failed', control: 'close', ready: id).primary,
      QueueTaskAction.close,
    );
    for (final state in ['withdrawn', 'superseded']) {
      expect(card(state, latest: id).primary, isNull);
      expect(card(state).secondary, [QueueTaskAction.copySummary]);
      final successor = card(state, latest: nextId);
      expect(successor.primary, QueueTaskAction.latest);
      expect(successor.versionId, nextId);
      expect(successor.secondary, [QueueTaskAction.copySummary]);
    }
    expect(card('completed').primary, QueueTaskAction.results);
    expect(card('completed').secondary, [QueueTaskAction.deleteRecord]);
  });

  test('closed exceptions keep their archive status and recorded actions', () {
    const nextId = 'GQ-fedcba9876543210';
    for (final task in [
      {'state': 'interrupted', 'review_closed': true},
      {
        'state': 'stopped',
        'control_receipts': [{'outcome': 'review_closed'}],
      },
    ]) {
      expect(QueuePresentation.taskLabel(task), '已异常结案');
      expect(QueuePresentation.canCleanup(task), isTrue);
      expect(QueuePresentation.needsAttention(task), isFalse);
      expect(QueuePresentation.taskSummary(task), contains('已异常结案'));
      final card = QueuePresentation.taskActionCard({
        ...task,
        'latest_ready_id': nextId,
      });
      expect(card.conclusion, contains('异常已结案'));
      expect(card.primary, QueueTaskAction.latestReady);
      expect(card.versionId, nextId);
      expect(card.secondary, [QueueTaskAction.logs, QueueTaskAction.copySummary]);
    }
  });

  test(
    'queue evidence retains phase and log times and distinguishes GPU receipts',
    () {
      final waiting = <String, dynamic>{
        'state': 'dispatching',
        'queue_stage': 'waiting_claim',
        'phase_updated_at': '2026-10-24T12:01:00Z',
      };
      expect(QueuePresentation.taskLabel(waiting), '等待 GPU 执行入口领取');
      expect(
        QueuePresentation.phaseEvidence(waiting),
        contains('10-24 20:01 北京时间'),
      );
      expect(
        QueuePresentation.taskLabel({...waiting, 'state': 'completed'}),
        '已完成',
      );
      expect(
        QueuePresentation.taskLabel({
          ...waiting,
          'queue_stage': 'future_stage',
        }),
        '正在投放',
      );
      final archived = {
        ...waiting,
        'state': 'completed',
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
      expect(
        QueuePresentation.progressEvidence(archived),
        'Step 803 / 850 · 存档训练日志（训练） · 步骤更新 10-24 20:02 北京时间',
      );
      for (final entry in {
        'step_log': '步骤日志',
        'runner_status': '执行器状态',
        'queue_state': '队列状态',
      }.entries) {
        expect(
          QueuePresentation.progressEvidence({
            'progress': {'source': entry.key},
          }),
          '暂无结构化训练进度 · ${entry.value} · 最近更新 时间暂无记录',
        );
      }
      expect(QueuePresentation.gpuHandoff(archived), 'GPU 设备已归还');
      expect(
        QueuePresentation.gpuHandoff({'gpu_handoff': 'awaiting_receipt'}),
        '等待执行器确认归还 GPU 设备',
      );
      expect(
        QueuePresentation.gpuHandoff({'gpu_handoff': 'closed'}),
        '平台已确认回收 GPU 实例',
      );
      expect(QueuePresentation.progressEvidence({}), isNull);
    },
  );

  test(
    'the action card uses queue phases, matching live counters and reported elapsed time',
    () {
      final waiting = QueuePresentation.taskActionCard({
        'state': 'waiting_gpu',
        'phase': '等待前序任务释放资源。',
      });
      expect(waiting.conclusion, '等待前序任务释放资源。');
      final running = <String, dynamic>{
        'state': 'running',
        'stage': 0,
        'steps': ['模型训练', '整理结果'],
        'phase_updated_at': '2026-10-24T12:01:00Z',
        'progress': {
          'source': 'training_log',
          'step_index': 0,
          'epoch': 2.5,
          'step': 25,
          'total_steps': 100,
          'updated_at': '2026-10-24T12:02:00Z',
        },
      };
      final live = QueuePresentation.taskActionCard(running);
      expect(live.conclusion, '正在执行：模型训练');
      expect(live.detail, contains('10-24 20:02'));
      expect(live.progress, [
        (label: 'Epoch 2.5', fraction: null),
        (label: 'Step 25 / 100', fraction: 0.25),
      ]);
      final later = QueuePresentation.taskActionCard({...running, 'stage': 1});
      expect(later.conclusion, '正在执行：整理结果');
      expect(later.progress, isEmpty);
      final cached = QueuePresentation.taskActionCard(
        running,
        connected: false,
      );
      expect(cached.detail, contains('上次快照'));
      final archived = QueuePresentation.taskActionCard({
        ...running,
        'progress': {...running['progress'], 'source': 'archived_training_log'},
      });
      expect(archived.progress, isEmpty);
      expect(
        QueuePresentation.taskActionCard({
          'state': 'completed',
          'elapsed': '18 分钟',
        }).detail,
        '总耗时 18 分钟',
      );
    },
  );
}
