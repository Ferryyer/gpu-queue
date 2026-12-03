import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('patch_probe', Path(__file__).with_name('patch_probe.py'))
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)


class ProbeTests(unittest.TestCase):
    def test_source_command_matches_deployed_probe(self):
        root = Path(__file__).resolve().parents[2]
        lines = (root / 'crates/sbm_parser/src/commands.rs').read_text().splitlines()
        line = next(line for line in lines if 'cmd:' in line and 'serverbox-gpu-status' in line)
        self.assertEqual(json.loads(line.split('cmd: ', 1)[1].rstrip(',')), p.NEW)
        sensors = next(lines[index + 1] for index, line in enumerate(lines) if 'key: SENSORS,' in line)
        self.assertEqual(json.loads(sensors.split('cmd: ', 1)[1].rstrip(',')), p.SENSORS)

    def test_native_gpu_takes_priority_and_bridge_is_opt_in(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            bin = home / 'bin'
            helper = home / '.local/bin/serverbox-gpu-status'
            bin.mkdir()
            helper.parent.mkdir(parents=True)
            helper.write_text('#!/bin/sh\nprintf bridge')
            helper.chmod(0o700)
            env = dict(os.environ, HOME=folder, PATH=str(bin))
            result = subprocess.check_output(['/bin/sh', '-c', p.NEW], env=env, text=True)
            self.assertEqual(result, 'bridge')
            native = bin / 'nvidia-smi'
            native.write_text('#!/bin/sh\nprintf native')
            native.chmod(0o700)
            result = subprocess.check_output(['/bin/sh', '-c', p.NEW], env=env, text=True)
            self.assertEqual(result, 'native')

    def test_script_patch_is_atomic_idempotent_and_keeps_backup(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'srvboxm_v87.sh'
            prefix = '#!/bin/sh\n\texec 2>&1\n\techo SrvBoxSep.b64.bnZpZGlh\n\t\t'
            sensor_segment = '\n\techo SrvBoxSep.b64.c2Vuc29ycw==\n\t\t'
            other_segment = '\n\techo unrelated\n\t\tsensors\n'
            original = prefix + p.OLD + sensor_segment + 'sensors' + other_segment
            path.write_text(original)
            path.chmod(0o700)
            inode = path.stat().st_ino
            self.assertTrue(p.patch_script(path))
            self.assertFalse(p.patch_script(path))
            patched = prefix + p.NEW + sensor_segment + p.SENSORS + other_segment
            self.assertEqual(path.read_text(), patched)
            self.assertNotEqual(path.stat().st_ino, inode)
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
            backup = path.with_suffix('.sh.before-gpu-monitor')
            self.assertEqual(backup.read_text(), original)
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)

            # Clients that already have the NVIDIA fix still need the sensor guard.
            path.write_text(prefix + p.NEW + sensor_segment + 'sensors' + other_segment)
            self.assertTrue(p.patch_script(path))
            self.assertFalse(p.patch_script(path))
            self.assertEqual(path.read_text(), patched)
            self.assertEqual(backup.read_text(), original)

            path.write_text(original)
            link = Path(folder) / 'srvboxm_v88.sh'
            link.symlink_to(path)
            self.assertFalse(p.patch_script(link))
            self.assertTrue(link.is_symlink())
            self.assertEqual(path.read_text(), original)

    def test_optional_sensors_output_is_empty_when_missing_and_preserved_when_present(self):
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / 'srvboxm_v88.sh'
            script.write_text(f'#!/bin/sh\nexec 2>&1\n{p.SENSORS_SEGMENT}sensors\n')
            self.assertTrue(p.patch_script(script))
            cmd = ['/bin/sh', str(script)]
            env = dict(os.environ, PATH=folder)
            marker = 'SrvBoxSep.b64.c2Vuc29ycw==\n'
            self.assertEqual(subprocess.check_output(cmd, env=env, text=True), marker)

            sensors = Path(folder) / 'sensors'
            sensors.write_text('#!/bin/sh\nprintf "fixture-sensor\\n"\n')
            sensors.chmod(0o700)
            self.assertEqual(subprocess.check_output(cmd, env=env, text=True), marker + 'fixture-sensor\n')


if __name__ == '__main__':
    unittest.main()
