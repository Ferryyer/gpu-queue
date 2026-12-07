import 'dart:convert';
import 'dart:io';

import 'package:dartssh2/dartssh2.dart';
import 'package:fl_lib/fl_lib.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:server_box/core/system_power.dart';
import 'package:server_box/data/model/app/error.dart';
import 'package:server_box/data/model/server/server.dart';
import 'package:server_box/data/model/server/server_private_info.dart';
import 'package:server_box/data/model/server/ssh_credential.dart';
import 'package:server_box/data/model/server/try_limiter.dart';
import 'package:server_box/data/provider/server/all.dart';
import 'package:server_box/data/provider/server/single.dart';
import 'package:server_box/data/res/store.dart';

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  test(
    'power recovery retires old SSH and resets only eligible retry budgets',
    () async {
      final temp = await Directory.systemTemp.createTemp(
        'test-power-recovery-',
      );
      addTearDown(() => temp.delete(recursive: true));
      Paths.doc = temp.path;
      SqliteDb.openInMemory();
      addTearDown(SqliteDb.close);
      await Stores.init();
      addTearDown(getIt.reset);
      addTearDown(TryLimiter.clear);
      Stores.setting.maxRetryCount.put(1);

      const credential = SshCredential(
        ip: 'gateway.example.test',
        user: 'test-user',
      );
      const live = Spi(id: 'transient', name: 'Transient', ssh: credential);
      const denied = Spi(id: 'denied', name: 'Denied', ssh: credential);
      const manual = Spi(id: 'manual', name: 'Manual', ssh: credential);
      const disabled = Spi(
        id: 'disabled',
        name: 'Disabled',
        ssh: credential,
        autoConnect: false,
      );
      Spi leased(String id, {required bool revoked}) {
        final folder = Directory('${temp.path}/ssh-client-bundles/device-$id')
          ..createSync(recursive: true);
        final key = File('${folder.path}/identity')
          ..writeAsStringSync('test only');
        File('${folder.path}/session.json').writeAsStringSync(
          jsonEncode({
            'lease_expires_at': revoked ? 4102444800 : 1,
            'revoked': revoked,
          }),
        );
        return Spi(
          id: id,
          name: id,
          ssh: credential.copyWith(keyPath: key.path),
        );
      }

      final expired = leased('expired', revoked: false);
      final revoked = leased('revoked', revoked: true);
      final spis = [live, denied, manual, disabled, expired, revoked];
      for (final spi in spis) {
        Stores.server.put(spi);
      }

      final oldClient = _HalfOpenClient();
      final polled = <String>[];
      final container = ProviderContainer(
        overrides: [
          for (final spi in spis)
            serverProvider(spi.id).overrideWith(
              () => _RecoveryServer(
                polled,
                client: spi == live ? oldClient : null,
                rejected: spi == denied,
              ),
            ),
        ],
      );
      addTearDown(container.dispose);
      container
          .read(systemPowerProvider.notifier)
          .update(const SystemPowerState(online: true));
      final servers = container.read(serversProvider.notifier);
      for (final spi in spis) {
        container.read(serverProvider(spi.id));
      }
      container
          .read(serverProvider(live.id).notifier)
          .updateConnection(ServerConn.finished);
      servers.closeOneServer(manual.id);
      for (final spi in spis) {
        TryLimiter.inc(spi.id);
        TryLimiter.inc('${spi.id}#shell');
      }

      servers.applySystemPowerState(
        const SystemPowerState(sleeping: true, online: false),
      );
      expect(oldClient.isClosed, isTrue);
      expect(container.read(serverProvider(live.id)).client, isNull);
      servers.applySystemPowerState(const SystemPowerState(online: false));
      await servers.refresh();
      expect(polled, isEmpty);
      expect(TryLimiter.canTry(live.id), isFalse);

      servers.applySystemPowerState(const SystemPowerState(online: true));
      await servers.refresh();
      expect(polled, [live.id]);
      expect(TryLimiter.canTry(live.id), isTrue);
      expect(TryLimiter.canTry('${live.id}#shell'), isTrue);
      for (final spi in [denied, expired, revoked, manual, disabled]) {
        expect(TryLimiter.canTry(spi.id), isFalse, reason: spi.id);
        expect(TryLimiter.canTry('${spi.id}#shell'), isFalse, reason: spi.id);
      }
      for (final spi in [denied, expired, revoked]) {
        await expectLater(
          container
              .read(serverProvider(spi.id).notifier)
              .ensureShellClient(interactive: false),
          throwsA(
            isA<SSHErr>().having(
              (error) => error.type,
              'type',
              SSHErrType.auth,
            ),
          ),
        );
      }
    },
  );
}

class _RecoveryServer extends ServerNotifier {
  _RecoveryServer(this.polled, {this.client, required this.rejected});

  final List<String> polled;
  final SSHClient? client;
  final bool rejected;

  @override
  ServerState build(String serverId) {
    final initial = super.build(serverId);
    if (rejected) {
      initial.status.err = const SSHErr(type: SSHErrType.auth);
      return initial.copyWith(conn: ServerConn.failed);
    }
    return initial.copyWith(client: client);
  }

  @override
  Future<void> refresh({bool interactive = false}) async {
    polled.add(state.spi.id);
  }
}

class _HalfOpenClient implements SSHClient {
  @override
  bool isClosed = false;

  @override
  void close() => isClosed = true;

  @override
  dynamic noSuchMethod(Invocation invocation) => super.noSuchMethod(invocation);
}
