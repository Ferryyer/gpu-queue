import 'dart:async';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:server_box/core/system_power.dart';

void main() {
  final binding = TestWidgetsFlutterBinding.ensureInitialized();
  const codec = StandardMethodCodec();

  test(
    'sleep and dark-wake events gate polling until a fresh online path',
    () async {
      final bridge = SystemPowerChannel();
      final states = <SystemPowerState>[];
      final initial = Completer<Map<String, Object>>();
      final messenger = binding.defaultBinaryMessenger;
      messenger.setMockMethodCallHandler(SystemPowerChannel.channel, (call) {
        expect(call.method, 'getState');
        return initial.future;
      });
      addTearDown(() {
        bridge.dispose();
        messenger.setMockMethodCallHandler(SystemPowerChannel.channel, null);
      });

      Map<String, Object> snapshot(int revision, bool sleeping, bool online) =>
          {'revision': revision, 'sleeping': sleeping, 'online': online};

      Future<void> emit(String name, Map<String, Object> payload) async {
        await messenger.handlePlatformMessage(
          SystemPowerChannel.channel.name,
          codec.encodeMethodCall(MethodCall(name, payload)),
          (_) {},
        );
      }

      final starting = bridge.start(states.add);
      await emit('willSleep', snapshot(1, true, false));
      await emit('networkChanged', snapshot(2, true, true));
      initial.complete(snapshot(0, false, true));
      await starting;
      await emit('didWake', snapshot(3, false, false));
      await emit('networkChanged', snapshot(4, false, true));
      await emit('networkChanged', snapshot(4, false, true));
      // An online-to-online route change is also a recovery edge.
      await emit('networkChanged', snapshot(5, false, true));

      expect(states.map((s) => s.allowsPolling(needsNetwork: true)), [
        false,
        false,
        false,
        true,
        true,
      ]);
      expect(states.map((s) => s.allowsPolling(needsNetwork: false)), [
        false,
        false,
        true,
        true,
        true,
      ]);
    },
  );
}
