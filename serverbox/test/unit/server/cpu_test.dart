import 'package:flutter_test/flutter_test.dart';
import 'package:server_box/data/model/server/cpu.dart';

/// How many cores a machine has, which is not how many rows `/proc/stat` has.
///
/// Both sources hand [Cpus] the aggregate "cpu" row first and one row per core
/// after it, and every caller that walks the cores starts at index 1. The
/// count did not: a two-core machine read as three, on the one card that
/// states it as a fact about the hardware.
void main() {
  SingleCpuCore core(String id) => SingleCpuCore(id, 1, 0, 0, 1, 0, 0, 0);

  test('the aggregate row is not a core', () {
    final cpus = Cpus()..update([core('cpu'), core('cpu0'), core('cpu1')]);

    expect(cpus.coresCount, 2);
  });

  test('a sample with nothing in it counts nothing', () {
    final cpus = Cpus()..update([]);

    expect(cpus.coresCount, 0);
  });

  group('a container quota', () {
    // What `cgroup_cpu` hands over: the total, and equal slices of it.
    List<SingleCpuCore> quota(int user, int sys, int idle) => [
      SingleCpuCore('cpu', user, sys, 0, idle, 0, 0, 0),
      for (var i = 0; i < 4; i++)
        SingleCpuCore('cpu$i', user ~/ 4, sys ~/ 4, 0, idle ~/ 4, 0, 0, 0),
    ];

    test('is told from cores read one by one', () {
      expect((Cpus()..update(quota(400, 80, 4000))).sharedQuota, isTrue);
      final machine = Cpus()
        ..update([
          SingleCpuCore('cpu', 30, 10, 0, 100, 2, 0, 1),
          SingleCpuCore('cpu0', 20, 5, 0, 50, 1, 0, 1),
          SingleCpuCore('cpu1', 10, 5, 0, 50, 1, 0, 0),
        ]);
      expect(machine.sharedQuota, isFalse);
      expect(Cpus().sharedQuota, isFalse);
    });

    test('reads full, not unknown, when idle steps back at full load', () {
      final cpus = Cpus()
        ..update(quota(4000, 800, 4000))
        ..update(quota(4800, 1000, 3996));
      expect(cpus.usedPercent(), 100);
      expect(cpus.idle, 0);
    });

    test('has no reading when its counters started over', () {
      final cpus = Cpus()
        ..update(quota(4000, 800, 40000))
        ..update(quota(40000, 8000, 4000));
      expect(cpus.usedPercent(), isNull);
    });
  });
}
