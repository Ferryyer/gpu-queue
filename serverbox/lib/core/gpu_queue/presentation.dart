import 'package:server_box/core/gpu_queue/protocol.dart';

enum QueueTaskAction {
  start('开始运行'),
  editMode('切回编辑模式'),
  revise('编辑草稿'),
  retry('基于此版重试'),
  withdrawDraft('撤回草稿'),
  removeFromQueue('移出队列'),
  moveUp('队列向前移动'),
  moveDown('队列向后移动'),
  logs('查看实时日志'),
  stop('停止任务'),
  stopResume('停止自动续跑'),
  latestReady('前往最新待启动版本'),
  close('确认异常结案'),
  copyError('复制报错给 Agent 排查'),
  latest('查看最新版本'),
  copySummary('复制任务摘要'),
  results('查看结果文件'),
  deleteRecord('删除历史记录');

  const QueueTaskAction(this.label);
  final String label;
}

class QueueTaskActionCardData {
  const QueueTaskActionCardData({
    required this.conclusion,
    this.detail,
    this.reason,
    this.primary,
    this.secondary = const [],
    this.versionId,
    this.progress = const [],
  });

  final String conclusion;
  final String? detail, reason, versionId;
  final QueueTaskAction? primary;
  final List<QueueTaskAction> secondary;
  final List<({String label, double? fraction})> progress;
}

enum QueueStepState {
  done('已完成'),
  current('正在执行'),
  stopping('等待停止确认'),
  stopped('已停止'),
  failed('执行失败'),
  interrupted('已中断'),
  unknown('状态待核查'),
  skipped('未执行'),
  pending('等待执行');

  const QueueStepState(this.label);
  final String label;
}

/// List sections, in display order. The queue comes first because its rows are
/// the reorderable prefix of the list.
enum QueueTaskGroup {
  queue('执行队列', '已授权，按顺序执行'),
  running('执行中', '每步成功后自动衔接'),
  ready('待你开始', '准备完成，由你决定'),
  attention('需要处理', '产物保留，不自动重跑'),
  ended('已结束', '快照与产物保留');

  const QueueTaskGroup(this.label, this.caption);
  final String label, caption;
}

typedef QueueTimelineEntry = ({String label, DateTime? at, String? detail});

/// Human-readable queue data. Missing values stay missing, and historical GPU
/// readings never become live metrics merely because an SSH session is open.
abstract final class QueuePresentation {
  static String taskStatus(Object? state) =>
      const {
        'ready': '待开始',
        'queued': '队列中',
        'waiting_gpu': '等待 GPU',
        'checking_resources': '核查资源',
        'dispatching': '正在投放',
        'starting': '启动中',
        'running': '运行中',
        'stopping': '已请求停止',
        'stopped': '已证实终止',
        'cancelled': '已取消',
        'superseded': '已被替代',
        'withdrawn': '已撤回',
        'completed': '已完成',
        'failed': '失败',
        'blocked': '需核查',
        'execution_unknown': '执行状态待核查',
        'interrupted': '已中断',
      }[state] ??
      '状态待核查';

  static const controlLabels = {
    'withdraw': '撤单',
    'stop': '停止任务',
    'close': '异常结案',
  };

  static const controlOutcomes = {
    'withdrawn': '撤单已确认',
    'stop_requested': '已记录停止请求',
    'review_closed': '已异常结案',
  };

  static num? _number(Object? value) =>
      value is num && value.isFinite && value >= 0 ? value : null;
  static String _decimal(num value) => value == value.roundToDouble()
      ? value.toInt().toString()
      : value.toStringAsFixed(1);
  static String _requirement(Object? value, String unit) {
    final number = _number(value);
    return number != null && number > 0 ? '${_decimal(number)} $unit' : '未提供';
  }

  static String requirements(Map<String, dynamic> task) {
    final resources = task['resources'] is Map
        ? task['resources'] as Map
        : const {};
    final type = resources['type'];
    return '${type is String && type.isNotEmpty ? '资源类型：$type\n' : ''}'
        '申请 GPU：${_requirement(resources['gpus'], '张 GPU')} · '
        '每卡显存：${_requirement(resources['memory_gb'] ?? task['memory'], 'GB')}';
  }

  static String compactRequirements(Map<String, dynamic> task) {
    final resources = task['resources'] is Map
        ? task['resources'] as Map
        : const {};
    final type = resources['type'];
    final memory = _number(resources['memory_gb'] ?? task['memory']);
    return '${type is String && type.isNotEmpty ? '$type · ' : ''}'
        '${_requirement(resources['gpus'], 'GPU')}'
        '${memory != null && memory > 0 ? ' / ${_decimal(memory)} GB' : ' · 显存未指定'}';
  }

  static Map<String, String> resourceSpecs(Map<String, dynamic> task) {
    final resources = task['resources'] is Map
        ? task['resources'] as Map
        : const {};
    final estimate = _number(resources['estimated_hours']);
    final limit = _number(task['runtime_limit_seconds']);
    return {
      '资源类型': _text(resources['type']) ?? '未提供',
      'GPU 数量': _requirement(resources['gpus'], '张'),
      '单卡显存': _requirement(resources['memory_gb'] ?? task['memory'], 'GB'),
      if (estimate != null && estimate > 0)
        '预计时长': estimate < 1
            ? _requirement((estimate * 60).round(), '分钟')
            : _requirement(estimate, '小时'),
      if (limit != null && limit > 0)
        '硬时限': limit % 60 == 0
            ? _requirement(limit / 60, '分钟')
            : _requirement(limit, '秒'),
    };
  }

  static String shortTaskId(String id) =>
      id.length > 11 ? '${id.substring(0, 11)}…' : id;

  static String? assignedInstance(Map<String, dynamic> task) {
    final execution = task['execution'];
    if (execution is Map && _text(execution['instance_id']) != null) {
      return QueueTarget.instance(task);
    }
    // A pending request UUID alone does not identify an allocated instance.
    if (const {'starting', 'running'}.contains(task['state']) ||
        _text(task['job_uuid']) != null ||
        QueueTarget.directory(task) != null) {
      return QueueTarget.instance(task);
    }
    return null;
  }

  static const _preparationEvents = {
    'CPU 准备检查通过，等待你在网页点击开始',
    'CPU 准备检查通过，等待本人启动授权',
    'CPU 准备检查已通过',
    '准备检查已通过，等待点击开始',
  };

  static String _preparationEvent(Object? state) =>
      state == 'ready' ? '准备检查已通过，等待点击开始' : 'CPU 准备检查已通过';

  static List<QueueTimelineEntry> timeline(Map<String, dynamic> task) {
    final state = task['state'];
    final events = (task['events'] as List? ?? []).whereType<String>().toList();
    final steps = (task['step_records'] as List? ?? []).whereType<Map>();
    final starts =
        steps.map((step) => taskTime(step['started_at'])).nonNulls.toList()
          ..sort();
    final finishes =
        steps.map((step) => taskTime(step['finished_at'])).nonNulls.toList()
          ..sort();
    final receipts = (task['control_receipts'] as List? ?? []).whereType<Map>();
    bool hasReceipt(String outcome) =>
        receipts.any((receipt) => receipt['outcome'] == outcome);
    QueueTimelineEntry entry(String label, [Object? at, String? detail]) =>
        (label: label, at: at is DateTime ? at : taskTime(at), detail: detail);

    const saved = '代码和配置已固定版本';
    const webApproval = '你在网页点击了开始，授权执行这一版完整流程';
    const autoApproval = 'Auto 模式自动同意，授权执行这一版完整流程';
    const resumeApproval = '按你启动时的自动续跑授权，从检查点继续';
    const chatApproval = '你在飞书对话确认了这一版任务的启动授权';
    const dispatched = '复用可用 GPU，完整流程已提交；每一步成功后才进入下一步';
    const stopRequest = '你在网页请求停止任务；已有产物保留，后续步骤不再执行';
    const stopped = '已确认任务停止；不会自动重跑；停止任务不等于释放 GPU';
    const withdrawn = '草稿已撤回，原快照已保留';
    const finished = {
      '全部步骤成功完成',
      '当前步骤失败，后续步骤停止；已有产物保留',
      '任务达到运行硬时限；进程已退出，已有产物和日志保留',
    };

    final finishEvent = events.where(finished.contains).lastOrNull;
    final closed = reviewClosed(task);
    final outcomes = <QueueTimelineEntry>[
      if (finishEvent != null || state == 'completed' || state == 'failed')
        entry(
          finishEvent ?? taskStatus(state),
          state == 'completed' || state == 'failed'
              ? (closed ? null : taskTime(task['phase_updated_at'])) ??
                    finishes.lastOrNull
              : null,
        ),
      if (!hasReceipt('stop_requested') &&
          !hasReceipt('withdrawn') &&
          state != 'cancelled' &&
          (task['stop_requested_at'] != null || events.contains(stopRequest)))
        entry('已记录停止请求', task['stop_requested_at']),
      if (!hasReceipt('withdrawn') &&
          (state == 'withdrawn' ||
              state == 'cancelled' ||
              events.contains(withdrawn)))
        entry(
          state == 'cancelled' ? '已移出队列' : '已手动撤回，未占用 GPU',
          task['withdrawn_at'] ?? task['stop_requested_at'],
        ),
      if (state == 'stopped' || events.contains(stopped))
        entry(events.contains(stopped) ? stopped : '已证实终止', task['stopped_at']),
      if (closed && !hasReceipt('review_closed'))
        entry('已异常结案', task['review_closed_at']),
      for (final receipt in receipts)
        if (controlOutcomes[receipt['outcome']] case final label?)
          entry(
            receipt['automatic'] == true ? '已确认实例失联并自动结案' : label,
            receipt['at'],
            [
              if (receipt['attempt'] case {'job': final String job}
                  when job.isNotEmpty)
                job,
              if (receipt['evidence'] case final String evidence
                  when evidence.isNotEmpty)
                evidence,
            ].join(' · '),
          ),
    ];
    // Keep stable ordering for simultaneous receipts and put undated outcomes last.
    final orderedOutcomes = outcomes.indexed.toList()
      ..sort((a, b) {
        final first = a.$2.at, second = b.$2.at;
        final order = first == null
            ? (second == null ? 0 : 1)
            : second == null
            ? -1
            : first.compareTo(second);
        return order == 0 ? a.$1.compareTo(b.$1) : order;
      });
    final handled = {
      saved,
      ..._preparationEvents,
      webApproval,
      autoApproval,
      resumeApproval,
      chatApproval,
      dispatched,
      stopRequest,
      stopped,
      withdrawn,
      ...finished,
    };
    return [
      if (task['created_at'] != null) entry('已提交任务', task['created_at']),
      if (events.contains(saved)) entry('代码和配置已保存'),
      if (events.any(_preparationEvents.contains))
        entry(_preparationEvent(state)),
      if (task['approved_at'] != null ||
          events.contains(webApproval) ||
          events.contains(chatApproval))
        entry(
          task['approval_receipt_id'] != null || events.contains(chatApproval)
              ? '已通过飞书确认启动授权'
              : switch (task['approval_source']) {
                  'auto' => 'Auto 模式已自动同意',
                  'resume' => '按续跑授权自动开始',
                  _ => '已确认启动授权',
                },
          task['approved_at'],
        ),
      if (task['claimed_at'] != null || state == 'dispatching')
        entry('正在派发任务', task['claimed_at']),
      if (events.contains(dispatched)) entry(dispatched),
      if (starts.isNotEmpty || state == 'running' || state == 'starting')
        entry(
          state == 'starting' ? '执行入口正在核验环境' : '任务已开始运行',
          starts.firstOrNull,
        ),
      for (final event in events)
        if (!handled.contains(event) && event.trim().isNotEmpty) entry(event),
      for (final outcome in orderedOutcomes) outcome.$2,
    ];
  }

  static String version(Map<String, dynamic> task) {
    final value = task['version'] ?? task['digest'];
    return value is String && value.trim().isNotEmpty ? value : '未提供';
  }

  /// Task timestamps are ISO 8601 with an explicit zone or Unix seconds.
  /// Reject ambiguous / malformed values; polling time is never a substitute.
  static DateTime? taskTime(Object? value) {
    if (value is num) {
      if (!value.isFinite || value <= 0 || value > 8640000000000) return null;
      return DateTime.fromMillisecondsSinceEpoch(
        (value * 1000).round(),
        isUtc: true,
      );
    }
    if (value is! String ||
        !RegExp(
          r'(Z|[+-]\d{2}:?\d{2})$',
          caseSensitive: false,
        ).hasMatch(value)) {
      return null;
    }
    return DateTime.tryParse(value)?.toUtc();
  }

  static DateTime? taskSortTime(Map<String, dynamic> task) {
    final times = [
      for (final key in ['updated_at', 'created_at', 'approved_at', 'claimed_at', 'stop_requested_at', 'stopped_at', 'review_closed_at'])
        taskTime(task[key]),
      for (final step in (task['step_records'] as List? ?? []).whereType<Map>()) ...[
        taskTime(step['started_at']), taskTime(step['finished_at']),
      ],
    ].whereType<DateTime>().toList()..sort();
    return times.lastOrNull;
  }

  static String taskUpdated(Map<String, dynamic> task) {
    final at = taskTime(task['updated_at']) ?? taskSortTime(task);
    if (at == null) return '时间未提供';
    final label = taskTime(task['updated_at']) != null
        ? '更新'
        : at == taskTime(task['created_at'])
        ? '提交'
        : '活动';
    return '$label ${_taskTimestamp(at)}';
  }

  static String _taskTimestamp(DateTime at) =>
      '${at.toUtc().add(const Duration(hours: 8)).year}-${detailTime(at)} 北京时间';

  static String detailTime(DateTime at) {
    final beijing = at.toUtc().add(const Duration(hours: 8));
    String two(int value) => value.toString().padLeft(2, '0');
    return '${two(beijing.month)}-${two(beijing.day)} '
        '${two(beijing.hour)}:${two(beijing.minute)}';
  }

  static const attentionStates = {'failed', 'interrupted', 'blocked', 'execution_unknown'};
  static const waitingStates = {'queued', 'waiting_gpu', 'checking_resources', 'dispatching'};
  static const runningStates = {'running', 'starting', 'stopping'};
  static const retiredDraftStates = {'superseded', 'withdrawn'};

  static bool reviewClosed(Map<String, dynamic> task) {
    final receipts = task['control_receipts'];
    return task['review_closed'] == true ||
        receipts is List &&
            receipts.any(
              (receipt) =>
                  receipt is Map && receipt['outcome'] == 'review_closed',
            );
  }

  static Map? _resume(Map<String, dynamic> task) =>
      task['resume'] is Map ? task['resume'] as Map : null;

  /// Whether a later segment may still start by itself.
  static bool resumeActive(Map<String, dynamic> task) {
    final resume = _resume(task);
    final segment = resume?['segment'], limit = resume?['max_attempts'];
    return segment is int &&
        limit is int &&
        segment <= limit &&
        resume!['stopped_at'] == null &&
        resume['result'] == null;
  }

  static String? resumeEvidence(Map<String, dynamic> task) {
    final resume = _resume(task);
    if (resume == null) return null;
    final segment = resume['segment'], limit = resume['max_attempts'];
    if (segment is! int || limit is! int) return null;
    final result = resume['result'];
    if (result is Map && _text(result['reason']) != null) {
      return result['state'] == 'resumed'
          ? '第 $segment 段到达平台时限，已自动续跑下一段。'
          : '自动续跑已停止：${result['reason']}';
    }
    if (task['state'] == 'ready' && task['approved_at'] == null) {
      return '允许自动续跑：开始后若到达平台 18 小时时限，会从检查点继续，'
          '最多 $limit 次，${resume['expires_days']} 天内有效。';
    }
    if (resume['stopped_at'] != null) return '第 $segment 段 · 自动续跑已由你停止。';
    final expiry = taskTime(resume['expires_at']);
    return '第 $segment 段 · 还可自动续跑 ${(limit - segment + 1).clamp(0, limit)} 次'
        '${expiry == null ? '' : '，授权至 ${detailTime(expiry)}'}';
  }

  static bool needsAttention(Map<String, dynamic> task) =>
      !reviewClosed(task) && attentionStates.contains(task['state']);
  static bool canCleanup(Map<String, dynamic> task) =>
      reviewClosed(task) || const {'completed', 'cancelled'}.contains(task['state']);

  static const _queueStages = {
    'feishu_auth': '等待飞书本人授权',
    'predecessor': '等待前序任务',
    'checking_resources': '资源状态核查中',
    'request_unknown': '申请回执待核查',
    'request_submitted': '资源申请已提交，等待平台',
    'resource_ready': '资源就绪，等待投放',
    'probing': '正在探测已有 GPU',
    'probe_timeout': '旧 GPU 探测超时',
    'replacement_submitting': '正在提交补申请',
    'replacement_submitted': '已补申请，等待平台',
    'compute_receipt': '等待计算投放回执',
    'waiting_claim': '等待 GPU 执行入口领取',
  };

  static String? _queueStage(Map<String, dynamic> task) =>
      waitingStates.contains(task['state'])
      ? _queueStages[task['queue_stage']]
      : null;

  static String taskLabel(Map<String, dynamic> task) =>
      reviewClosed(task) ? '已异常结案' : _queueStage(task) ?? taskStatus(task['state']);

  static String _evidenceTime(Object? value) {
    final at = taskTime(value);
    return at == null ? '时间暂无记录' : '${detailTime(at)} 北京时间';
  }

  static String? phaseEvidence(Map<String, dynamic> task) {
    final updated = task['phase_updated_at'];
    if (reviewClosed(task)) {
      return updated == null ? null : '已异常结案 · 阶段更新 ${_evidenceTime(updated)}';
    }
    if (task['state'] == 'ready') return null;
    final phase = _text(task['phase']);
    final stage = _queueStage(task);
    if (phase == null && stage == null && updated == null) return null;
    return [
      stage ?? phase ?? taskStatus(task['state']),
      if (stage != null && phase != null && phase != stage) phase,
      '阶段更新 ${_evidenceTime(updated)}',
    ].join(' · ');
  }

  static String? progressEvidence(
    Map<String, dynamic> task, {
    bool includeCounters = true,
  }) {
    final progress = task['progress'];
    if (progress is! Map) return null;
    final source = progress['source'];
    final updated = _evidenceTime(progress['updated_at']);
    if (source == 'training_log' || source == 'archived_training_log') {
      final names = task['steps'];
      final index = progress['step_index'];
      final name =
          names is List && index is int && index >= 0 && index < names.length
          ? _text(names[index])
          : null;
      final archived = source == 'archived_training_log';
      final label = archived ? '存档训练日志' : '训练日志';
      return [
        if (includeCounters)
          for (final counter in _trainingCounters(progress)) counter.label,
        name == null ? label : '$label（$name）',
        '${archived ? '步骤' : '日志'}更新 $updated',
      ].join(' · ');
    }
    final label = const {
      'step_log': '步骤日志',
      'runner_status': '执行器状态',
      'queue_state': '队列状态',
    }[source];
    return label == null ? null : '暂无结构化训练进度 · $label · 最近更新 $updated';
  }

  static String? gpuHandoff(Map<String, dynamic> task) => const {
    'awaiting_receipt': '等待执行器确认归还 GPU 设备',
    'artifacts_pending': 'GPU 设备已归还，等待核验共享产物',
    'returned': 'GPU 设备已归还',
    'closed': '平台已确认回收 GPU 实例',
  }[task['gpu_handoff']];

  static bool matches(Map<String, dynamic> task, String filter) => switch (filter) {
    'ready' => task['state'] == 'ready',
    'waiting' => waitingStates.contains(task['state']),
    'running' => runningStates.contains(task['state']),
    'failed' => needsAttention(task),
    'history' => reviewClosed(task) || retiredDraftStates.contains(task['state']) ||
        {'completed', 'stopped', 'cancelled', 'failed', 'interrupted'}.contains(task['state']),
    _ => true,
  };

  static String nextAction(Map<String, dynamic> task) => reviewClosed(task)
      ? '核查依据见事件。可以查看任务日志和已有产物。'
      : switch (task['state']) {
    'ready' => '核对资源需求后，点击开始。',
    'queued' => '已收到启动授权，等待调度。无需重复提交。',
    'waiting_gpu' => '正在等待满足资源条件，具体原因见任务阶段。请核对申请回执、显存与已有任务；回执不明时不要重复申请。',
    'checking_resources' => '正在检查已有 GPU 的可用性。查询超时不代表实例已释放。',
    'dispatching' || 'starting' => '启动授权已交给执行端，正在确认运行状态。请勿重复提交。',
    'running' => '正在执行。可以查看各步骤日志和已经生成的结果。',
    'stopping' => '停止请求已记录，等待执行端确认。停止任务不等于释放 GPU。',
    'completed' => '流程已完成，可查看结果。GPU 是否释放以平台回执为准。',
    'failed' || 'interrupted' => '查看失败步骤与日志，修复后提交新版本，再手动开始。',
    'superseded' => '此任务已被新版本替代。',
    'withdrawn' => '已手动撤回，未占用 GPU。',
    'blocked' || 'execution_unknown' => '先核对申请和执行端状态，避免重复申请或重复运行。',
    'stopped' || 'cancelled' => '这一版已结束；如需再运行，请提交新版本。已有产物保留。',
    _ => '服务返回了尚未识别的状态，请在连接诊断中核对版本并联系维护者。',
  };

  /// Deliberately excludes logs, paths, hostnames and credentials.
  static String handoff(Map<String, dynamic> task) =>
      '请检查 Inspire Queue 任务 ${task['id']}（版本 ${version(task)}）。\n'
      '状态：${taskLabel(task)}\n'
      '资源：${compactRequirements(task)}\n'
      '${taskUpdated(task)}\n'
      '下一步：${nextAction(task)}\n'
      '请先只读核查；不要直接申请 GPU、重跑任务或改写启动授权。修复后提交新版本，等待我点击开始。';

  static String taskSummary(Map<String, dynamic> task) =>
      'Inspire Queue 任务 ${task['id']}（版本 ${version(task)}）\n'
      '状态：${taskLabel(task)}\n'
      '资源：${compactRequirements(task)}\n'
      '${taskUpdated(task)}';

  /// What can be proven about one step. A missing receipt never becomes
  /// success, failure or a confirmed exit.
  static QueueStepState stepState(Map<String, dynamic> task, int index) {
    final records = task['step_records'];
    final record = records is List && index < records.length
        ? records[index]
        : null;
    final recorded = record is Map ? record['state'] : null;
    final state = task['state'], stage = task['stage'];
    if (recorded == 'completed' || state == 'completed') {
      return QueueStepState.done;
    }
    if (retiredDraftStates.contains(state)) return QueueStepState.skipped;
    if (state == 'cancelled' || state == 'stopped') {
      return index == stage && record is Map
          ? QueueStepState.stopped
          : QueueStepState.skipped;
    }
    switch (recorded) {
      case 'stopped':
        return QueueStepState.stopped;
      case 'failed':
        return QueueStepState.failed;
      case 'interrupted':
        return QueueStepState.interrupted;
    }
    if (state == 'stopping' && index == stage) return QueueStepState.stopping;
    if (const {'blocked', 'execution_unknown', 'stopping'}.contains(state)) {
      return QueueStepState.unknown;
    }
    if (state == 'failed' || state == 'interrupted') {
      if (stage is! int) return QueueStepState.unknown;
      if (index == stage) {
        return state == 'failed'
            ? QueueStepState.failed
            : QueueStepState.interrupted;
      }
      return index > stage ? QueueStepState.skipped : QueueStepState.unknown;
    }
    if (state == 'running' && index == stage) return QueueStepState.current;
    return QueueStepState.pending;
  }

  static QueueTaskGroup group(Map<String, dynamic> task) {
    final state = task['state'];
    if (reviewClosed(task)) return QueueTaskGroup.ended;
    if (needsAttention(task)) return QueueTaskGroup.attention;
    if (waitingStates.contains(state)) return QueueTaskGroup.queue;
    if (runningStates.contains(state)) return QueueTaskGroup.running;
    if (state == 'ready') return QueueTaskGroup.ready;
    return QueueTaskGroup.ended;
  }

  /// The service reports these in the heartbeat; neither is a task failure.
  static ({String title, String detail, bool auth})? serviceNotice(
    Object? heartbeat,
  ) {
    if (heartbeat is! Map) return null;
    final auth = heartbeat['feishu_auth'];
    if (auth is Map && auth['state'] == 'blocked') {
      return (
        title: '等待飞书本人授权，尚未投放计算',
        detail: [
          ?_text(auth['message']),
          '最近核查 ${_evidenceTime(auth['checked_at'])}',
          '最近核验成功 ${_evidenceTime(auth['last_success_at'])}',
        ].join(' · '),
        auth: true,
      );
    }
    final error = _text(heartbeat['error']);
    return error == null
        ? null
        : (title: '调度服务报告异常', detail: error, auth: false);
  }

  /// Where a waiting task stands between approval, allocation and dispatch.
  static String? queueReceipt(Map<String, dynamic> task, Object? heartbeat) {
    if (reviewClosed(task) || !waitingStates.contains(task['state'])) {
      return null;
    }
    final request = _text(task['request_uuid']);
    final resources = heartbeat is Map ? heartbeat['resources'] : null;
    final recorded = [
      if (resources is List)
        for (final resource in resources.whereType<Map>())
          if (resource['id'] == request) resource['recorded_phase'],
    ].firstOrNull;
    final allocation = request == null
        ? '尚未申请资源'
        : switch (recorded) {
            'submitted' => '资源申请已提交',
            'submitting' || 'submission_unknown' => '资源申请回执待核查',
            _ => '已有资源申请记录',
          };
    final dispatch = _text(task['job_uuid']) != null
        ? '已投放计算'
        : task['claimed_at'] != null
        ? '投放回执待核查'
        : '尚未投放计算';
    return [
      allocation,
      dispatch,
      if (heartbeat is Map && heartbeat['checked_at'] != null)
        '最近队列核查 ${_evidenceTime(heartbeat['checked_at'])}',
    ].join(' · ');
  }

  static QueueTaskActionCardData taskActionCard(
    Map<String, dynamic> task, {
    bool auto = false,
    bool connected = true,
    int? queueRank,
  }) {
    final state = task['state'];
    final control = task['control_action'];
    final action = control is Map ? control['action'] : null;
    final phase = _text(task['phase']);
    final latest = _text(task['latest_task_id']);
    final latestReady = _text(task['latest_ready_id']);
    const summary = QueueTaskAction.copySummary;
    final retry = !auto && task['version_action'] == 'retry';
    final resume = resumeActive(task);
    if (reviewClosed(task)) {
      final result = _resume(task)?['result'];
      final resumed = result is Map && result['state'] == 'resumed';
      final successor = resumed
          ? (latest != task['id'] ? latest : null)
          : latestReady != task['id'] ? latestReady : null;
      return QueueTaskActionCardData(
        conclusion: resumed ? '到达平台时限，已从检查点自动续跑。' : '异常已结案，原任务和产物已保留。',
        detail: nextAction(task),
        primary: successor == null
            ? null
            : resumed ? QueueTaskAction.latest : QueueTaskAction.latestReady,
        versionId: successor,
        secondary: [if (retry) QueueTaskAction.retry, QueueTaskAction.logs, summary],
      );
    }
    switch (state) {
      case 'ready':
        return QueueTaskActionCardData(
          conclusion: '准备就绪，点击开始后将复用或申请所需 GPU。',
          detail: auto ? 'Auto 模式由服务器自动同意，通常几秒内开始。' : null,
          primary: QueueTaskAction.start,
          secondary: [
            if (auto) QueueTaskAction.editMode,
            if (!auto && task['version_action'] == 'revise') QueueTaskAction.revise,
            if (action == 'withdraw') QueueTaskAction.withdrawDraft,
          ],
        );
      case 'queued':
      case 'waiting_gpu':
      case 'checking_resources':
      case 'dispatching':
        final waiting = switch (state) {
          'waiting_gpu' => '正在等待满足要求的 GPU 资源。',
          'checking_resources' => '正在探测已有 GPU 并核对可用资源。',
          'dispatching' => '正在核对计算投放回执。',
          _ => '已获启动授权，正在等待调度。',
        };
        return QueueTaskActionCardData(
          conclusion: state == 'queued' && queueRank != null
              ? '当前排在第 $queueRank 位，等待调度。'
              : phase ?? waiting,
          detail: state == 'queued' && queueRank != null && phase != '等待执行'
              ? phase
              : null,
          secondary: [
            if (action == 'withdraw') QueueTaskAction.removeFromQueue,
            if (action == 'stop') QueueTaskAction.stop,
            if (resume) QueueTaskAction.stopResume,
            if (!auto && queueRank != null) ...[
              QueueTaskAction.moveUp,
              QueueTaskAction.moveDown,
            ],
          ],
        );
      case 'starting':
      case 'running':
      case 'stopping':
        final progress = task['progress'] is Map
            ? task['progress'] as Map
            : const {};
        final names = task['steps'] is List ? task['steps'] as List : const [];
        final records = task['step_records'] is List
            ? task['step_records'] as List
            : const [];
        final running = records.indexWhere(
          (record) => record is Map && record['state'] == 'running',
        );
        final stepIndex = running >= 0
            ? running
            : task['stage'] ?? progress['step_index'];
        final name =
            stepIndex is int && stepIndex >= 0 && stepIndex < names.length
            ? _text(names[stepIndex])
            : null;
        final counters =
            progress['source'] == 'training_log' &&
                (stepIndex == null || progress['step_index'] == stepIndex)
            ? _trainingCounters(progress)
            : const <({String label, double? fraction})>[];
        final times = [
          taskTime(progress['updated_at']),
          taskTime(task['phase_updated_at']),
          taskSortTime(task),
        ].nonNulls.toList()..sort();
        final updated = times.lastOrNull;
        return QueueTaskActionCardData(
          conclusion: switch (state) {
            'starting' => phase ?? '执行端正在核验环境并启动任务。',
            'stopping' => phase ?? '已请求停止，正在等待执行端确认。',
            _ => name == null ? phase ?? '任务正在运行。' : '正在执行：$name',
          },
          detail: [
            if (state == 'starting' && name != null) '下一步骤：$name',
            if (state == 'running' && name != null && phase != null &&
                phase != '正在执行任务步骤')
              phase,
            if (!connected) '连接中断，显示上次快照。',
            if (updated != null) '最近更新 ${detailTime(updated)}',
          ].join('\n'),
          progress: counters,
          primary: QueueTaskAction.logs,
          secondary: [
            if (action == 'stop') QueueTaskAction.stop,
            if (resume && state != 'stopping') QueueTaskAction.stopResume,
            if (action == 'close') QueueTaskAction.close,
          ],
        );
      case 'failed':
      case 'interrupted':
      case 'execution_unknown':
      case 'blocked':
        final unresolved =
            state == 'execution_unknown' ||
            state == 'blocked' ||
            action == 'stop';
        final successor = latestReady != task['id'] ? latestReady : null;
        return QueueTaskActionCardData(
          conclusion: switch (state) {
            'failed' => '任务执行失败，后续步骤已停止。',
            'interrupted' => '任务执行已中断。',
            _ => '执行回执待核查。',
          },
          reason: _text(task['failureReason']) ?? phase,
          detail: unresolved
              ? resume && state == 'execution_unknown'
                    ? '确认实例已过平台时限且失联后，会从检查点自动续跑，无需操作。'
                    : '原执行可能仍占用 GPU，后续任务可能需要等待资源。'
              : '这一版不会自动重跑，后续任务按队列调度。',
          primary: successor != null
              ? QueueTaskAction.latestReady
              : action == 'close'
              ? QueueTaskAction.close
              : null,
          versionId: successor,
          secondary: [
            if (retry) QueueTaskAction.retry,
            QueueTaskAction.copyError,
            if (action == 'close' && successor != null)
              QueueTaskAction.close,
            if (action == 'stop') QueueTaskAction.stop,
          ],
        );
      case 'withdrawn':
      case 'superseded':
        final successor = latest != task['id'] ? latest : null;
        return QueueTaskActionCardData(
          conclusion: nextAction(task),
          primary: successor == null ? null : QueueTaskAction.latest,
          versionId: successor,
          secondary: [summary],
        );
      case 'completed':
        final elapsed = _text(task['elapsed']);
        return QueueTaskActionCardData(
          conclusion: '全部步骤已完成。',
          detail: elapsed == null ? '总耗时未提供' : '总耗时 $elapsed',
          primary: QueueTaskAction.results,
          secondary: [QueueTaskAction.deleteRecord],
        );
      default:
        return QueueTaskActionCardData(
          conclusion: nextAction(task),
          secondary: [
            if (retry) QueueTaskAction.retry,
            if (action == 'close') QueueTaskAction.close,
            summary,
          ],
        );
    }
  }

  static String? _text(Object? value) =>
      value is String && value.trim().isNotEmpty ? value.trim() : null;

  static List<({String label, double? fraction})> _trainingCounters(
    Map progress,
  ) => [
    _taskProgress(progress['epoch'], progress['total_epochs'], 'Epoch'),
    _taskProgress(progress['step'], progress['total_steps'], 'Step'),
  ].nonNulls.toList();

  static ({String label, double? fraction})? _taskProgress(
    Object? value,
    Object? total,
    String label,
  ) {
    final current = _number(value), count = _number(total);
    if (current == null) return null;
    if (count == null || count == 0 || current > count) {
      return (label: '$label $current', fraction: null);
    }
    return (label: '$label $current / $count', fraction: current / count);
  }

  static DateTime? sampleTime(Map<String, dynamic> resource) {
    final at = _number(resource['telemetry']?['at']);
    if (at == null || at <= 0 || at > 8640000000000) return null;
    return DateTime.fromMillisecondsSinceEpoch((at * 1000).round());
  }

  static String sampleAge(Map<String, dynamic> resource, DateTime now) {
    final at = sampleTime(resource);
    if (at == null) return '尚未采样';
    final seconds = now.difference(at).inSeconds;
    if (seconds < -5) return '采样时间异常';
    if (seconds < 5) return '刚刚采样';
    if (seconds < 60) return '$seconds 秒前采样';
    if (seconds < 3600) return '${seconds ~/ 60} 分钟前采样';
    if (seconds < 86400) return '${seconds ~/ 3600} 小时前采样';
    return '${seconds ~/ 86400} 天前采样';
  }

  static String sampleAbsolute(Map<String, dynamic> resource) {
    final at = sampleTime(resource)?.toLocal();
    if (at == null) return '未提供采样时间';
    String two(int value) => value.toString().padLeft(2, '0');
    return '${at.year}-${two(at.month)}-${two(at.day)} '
        '${two(at.hour)}:${two(at.minute)}:${two(at.second)} ${at.timeZoneName}';
  }

  static String resourceOwnership(Map<String, dynamic> resource) =>
      const {'queue': '任务台申请', 'member': '成员已有申请'}[resource['ownership']] ??
      '归属待核查';

  static String? resourceRelease(Map<String, dynamic> resource) {
    final release = resource['release'];
    if (release is! Map) return null;
    return _text(release['reason']) ??
        const {
          'armed': '等待已批准任务完成 GPU 阶段并确认归还设备',
          'pending_interface': '释放意图已保存，等待平台回收回执',
          'pending_confirmation': '等待平台回收回执',
          'confirmed': '平台已确认回收该实例',
        }[release['state']];
  }

  static String resourceStatus(Map<String, dynamic> resource) {
    final status = resource['status'];
    if (status == 'closed') return '已记录关闭';
    if (status == 'failed') return '申请或启动失败';
    final monitor = resource['monitor'];
    final recovery = monitor is Map ? monitor['state'] : null;
    return const {
      'retry': '正在恢复采样',
      'waiting': '查询超时，等待原查询回执',
      'reconciling': '正在核对原查询回执',
      'sampling': '正在重新采样',
    }[recovery] ?? const {
      'pending': '等待资源就绪',
      'ready': '实例就绪，等待采样',
      'unknown': '采样连接待核查',
    }[status] ?? '采样已过期';
  }

  static List<QueueGpuReading> gpus(
    Map<String, dynamic> resource,
    DateTime now, {
    required bool connected,
  }) {
    final raw = resource['telemetry']?['gpus'];
    if (raw is! List) return [];
    final fresh = QueueTarget.fresh(resource, now, connected: connected);
    return [
      for (final gpu in raw.whereType<Map>()) QueueGpuReading(gpu, fresh),
    ];
  }
}

class QueueGpuReading {
  QueueGpuReading(this._gpu, this.fresh);
  final Map _gpu;
  final bool fresh;
  num? _metric(String key) =>
      fresh ? QueuePresentation._number(_gpu[key]) : null;

  Object? get index => _gpu['index'];
  Object? get name => _gpu['name'];
  double? get utilizationPercent {
    final value = _metric('utilization');
    return value == null || value > 100 ? null : value.toDouble();
  }

  double? get usedMb => _metric('used_mb')?.toDouble();
  double? get totalMb => _metric('total_mb')?.toDouble();
  num? get temperatureC => _metric('temperature_c');

  /// Null unless both values are usable together.
  double? get memoryFraction {
    final used = usedMb, total = totalMb;
    return used == null || total == null || total <= 0 || used > total
        ? null
        : used / total;
  }

  String get title {
    final index = QueuePresentation._number(_gpu['index']);
    final name = _gpu['name'];
    return 'GPU ${index == null ? '—' : QueuePresentation._decimal(index)} · '
        '${name is String && name.isNotEmpty ? name : '型号未提供'}';
  }

  String get utilization {
    final value = utilizationPercent;
    return value == null ? '—' : '${QueuePresentation._decimal(value)}%';
  }

  String get memory {
    String gib(num? value) =>
        value == null ? '—' : (value / 1024).toStringAsFixed(1);
    return '${gib(usedMb)} / ${gib(totalMb)} GiB';
  }

  String get temperature {
    final value = temperatureC;
    return value == null ? '—' : '${QueuePresentation._decimal(value)} °C';
  }
}
