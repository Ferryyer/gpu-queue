import 'dart:async';
import 'package:flutter/foundation.dart';
import 'package:server_box/core/gpu_queue/monitor.dart';

enum QueueConnection { existing, automatic, interactive }

typedef QueueRequest =
    Future<Map<String, dynamic>> Function(
      String path,
      Map<String, dynamic>? body,
      QueueConnection connection,
    );

/// Owns polling and explicit actions, independently of the borrowed SSH client.
/// There is no action queue to replay when transport comes back.
class QueueSession extends ChangeNotifier {
  QueueSession({
    required this.request,
    required this.identity,
    String autoFor = '',
    required this.saveAuto,
    bool transportAvailable = true,
    bool poll = true,
  }) : _transportAvailable = transportAvailable, _autoFor = autoFor {
    if (poll) {
      _timer = Timer.periodic(const Duration(seconds: 5), (_) => refresh());
      scheduleMicrotask(refresh);
    }
  }
  final QueueRequest request;
  final String Function() identity;
  final void Function(String) saveAuto;

  /// The service the user turned Auto mode on for. Another one, or this one
  /// pointed elsewhere, has to be turned on again.
  String _autoFor;
  bool get auto => _autoFor.isNotEmpty && _autoFor == identity();

  /// Versions Auto mode already asked to start. Each is asked for once: a lost
  /// reply is checked by a person, never replayed.
  final _autoAsked = <String>{};
  Timer? _timer;
  String? _snapshotIdentity;
  bool _disposed = false;
  bool _transportAvailable;
  bool _refreshAfterRecovery = false;
  int _transportGeneration = 0;
  bool loading = false, acting = false, connected = false;
  String? error;
  DateTime? sampledAt;
  Map<String, dynamic> snapshot = {};
  Map<String, dynamic>? health;
  bool diagnosing = false;
  String? diagnosticError;
  final history = QueueMonitorHistory();
  bool get hasSnapshot => _snapshotIdentity == identity();
  List<Map<String, dynamic>> get tasks =>
      hasSnapshot ? (snapshot['tasks'] as List? ?? []).cast<Map<String, dynamic>>() : [];
  List<Map<String, dynamic>> get resources =>
      hasSnapshot ? (snapshot['heartbeat']?['resources'] as List? ?? [])
          .cast<Map<String, dynamic>>() : [];
  Map? get heartbeat =>
      hasSnapshot ? snapshot['heartbeat'] as Map? : null;
  int get revision => snapshot['revision'] as int? ?? 0;
  void _notify() {
    if (!_disposed) notifyListeners();
  }

  void setAuto(bool value) {
    _autoFor = value ? identity() : '';
    saveAuto(_autoFor);
    _notify();
    unawaited(_approveReady());
  }

  /// The versions waiting for nothing but a start, oldest first.
  List<Map<String, dynamic>> get awaitingStart =>
      [
        for (final task in tasks)
          if (task['state'] == 'ready' &&
              task['id'] is String &&
              task['digest'] is String &&
              task['approved_at'] == null &&
              task['claimed_at'] == null &&
              task['stop_requested_at'] == null &&
              task['successor_task_id'] == null)
            task,
      ]..sort(
        (a, b) => '${a['created_at'] ?? ''}'.compareTo(
          '${b['created_at'] ?? ''}',
        ),
      );

  /// Auto mode: starts what is ready exactly as the button does, one at a time
  /// and each from the state the last one returned.
  Future<void> _approveReady() async {
    while (!_disposed && auto && connected && !acting && !loading) {
      final task = awaitingStart
          .where((task) => !_autoAsked.contains('${task['id']}:${task['digest']}'))
          .firstOrNull;
      if (task == null) return;
      _autoAsked.add('${task['id']}:${task['digest']}');
      try {
        await action('/api/tasks/${task['id']}/start', {
          'digest': task['digest'],
        });
      } catch (_) {
        // [action] has put it in [error]; the task keeps its start button.
        return;
      }
    }
  }

  Future<Map<String, dynamic>> _request(
    String path,
    Map<String, dynamic>? body,
    QueueConnection connection,
  ) async {
    final destination = identity();
    final data = await request(path, body, connection);
    if (destination != identity()) throw StateError('服务器配置已变化，请重新同步');
    return data;
  }

  Future<void> refresh({bool connect = false}) async {
    if (_disposed || !_transportAvailable || loading || acting) return;
    final generation = _transportGeneration;
    loading = true;
    _notify();
    try {
      final data = await _request(
        '/api/state',
        null,
        connect ? QueueConnection.interactive : QueueConnection.automatic,
      );
      if (_disposed || generation != _transportGeneration) return;
      _validateSnapshot(data);
      snapshot = data;
      // Samples of another service must not continue this one's trend.
      if (_snapshotIdentity != identity()) history.clear();
      _snapshotIdentity = identity();
      history.update(resources, DateTime.now(), connected: true);
      final recovered = !connected;
      connected = true;
      error = null;
      sampledAt = DateTime.now();
      if (recovered && diagnosticError != null && !diagnosing) {
        unawaited(diagnose());
      }
    } catch (e) {
      if (_disposed || generation != _transportGeneration) return;
      connected = false;
      error = e.toString();
    } finally {
      loading = false;
      _notify();
      _refreshRecoveredTransport();
      unawaited(_approveReady());
    }
  }

  void transportChanged({required bool available}) {
    _transportGeneration++;
    _transportAvailable = available;
    _refreshAfterRecovery = available;
    connected = false;
    _notify();
    // The server status poll can begin preparing its replacement SSH client
    // before the task page also asks for status.
    scheduleMicrotask(_refreshRecoveredTransport);
  }

  void _refreshRecoveredTransport() {
    if (_disposed || !_refreshAfterRecovery || loading || acting) return;
    _refreshAfterRecovery = false;
    unawaited(refresh());
  }

  static void _validateSnapshot(Map<String, dynamic> data) {
    final tasks = data['tasks'];
    final heartbeat = data['heartbeat'];
    if (tasks is! List || tasks.any((t) => t is! Map<String, dynamic>) ||
        (heartbeat != null && heartbeat is! Map) ||
        (data['revision'] != null && data['revision'] is! int)) {
      throw StateError('任务服务数据格式不兼容，请更新个人任务服务');
    }
    final resources = heartbeat is Map ? heartbeat['resources'] : null;
    if (resources != null && (resources is! List ||
        resources.any((r) => r is! Map<String, dynamic>))) {
      throw StateError('GPU 资源数据格式不兼容，请更新个人任务服务');
    }
  }

  Future<void> diagnose({bool connect = false}) async {
    if (_disposed || diagnosing) return;
    diagnosing = true;
    health = null;
    diagnosticError = null;
    _notify();
    try {
      if (connect) await refresh(connect: true);
      if (_disposed) return;
      final data = await _request('/api/health', null, QueueConnection.existing);
      if (_disposed) return;
      if (data['service'] != 'gpuq' || data['owner'] is! String || data['uid'] is! int) {
        throw StateError('未识别到个人 Inspire Queue 服务，请核对服务器');
      }
      health = data;
    } catch (e) {
      if (!_disposed) diagnosticError = e.toString();
    } finally {
      diagnosing = false;
      _notify();
    }
  }

  Future<Map<String, dynamic>> action(
    String path,
    Map<String, dynamic> body,
  ) async {
    if (_disposed) throw StateError('任务页已关闭');
    if (acting || loading) throw StateError('正在同步，请稍后重试');
    if (auto && RegExp(r'/(reorder|revise|retry)$').hasMatch(path)) {
      throw StateError('请先切回编辑模式');
    }
    if (!connected || _snapshotIdentity != identity()) {
      throw StateError('任务服务未连接或配置已变化，请先重试');
    }
    acting = true;
    _notify();
    try {
      final data = await _request(path, body, QueueConnection.existing);
      if (_disposed) return data;
      _validateSnapshot(data);
      snapshot = data;
      sampledAt = DateTime.now();
      error = null;
      return data;
    } catch (e) {
      connected = false;
      error = '$e；请刷新核对操作结果，不会自动重试';
      rethrow;
    } finally {
      acting = false;
      _notify();
      _refreshRecoveredTransport();
    }
  }

  @override
  void dispose() {
    _disposed = true;
    _timer?.cancel();
    super.dispose();
  }
}
