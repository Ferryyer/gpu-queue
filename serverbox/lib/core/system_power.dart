import 'package:flutter/services.dart';

class SystemPowerState {
  const SystemPowerState({this.sleeping = false, required this.online});

  final bool sleeping;
  final bool online;

  bool allowsPolling({required bool needsNetwork}) =>
      !sleeping && (online || !needsNetwork);
}

/// Receives complete snapshots, including in events sent during the initial
/// query. The revision keeps a delayed query reply from undoing a newer edge.
class SystemPowerChannel {
  static const channel = MethodChannel('work.inspirequeue/system-power');

  int _revision = -1;
  bool _active = false;

  Future<void> start(void Function(SystemPowerState) onState) async {
    _active = true;
    void accept(Object? payload) {
      if (!_active ||
          payload is! Map ||
          payload['revision'] is! int ||
          payload['sleeping'] is! bool ||
          payload['online'] is! bool) {
        return;
      }
      final revision = payload['revision'] as int;
      if (revision <= _revision) return;
      _revision = revision;
      onState(
        SystemPowerState(
          sleeping: payload['sleeping'] as bool,
          online: payload['online'] as bool,
        ),
      );
    }

    channel.setMethodCallHandler((call) async {
      switch (call.method) {
        case 'willSleep':
        case 'didWake':
        case 'networkChanged':
          accept(call.arguments);
      }
    });
    try {
      accept(await channel.invokeMethod<Object?>('getState'));
    } on MissingPluginException {
      if (_active && _revision < 0) {
        onState(const SystemPowerState(online: true));
      }
    }
  }

  void dispose() {
    _active = false;
    channel.setMethodCallHandler(null);
  }
}
