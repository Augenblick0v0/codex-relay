"""Resource-limit wiring for the offline container runner.

Docker itself is never started here: every subprocess boundary is mocked and
all files live in temporary synthetic directories.
"""
import contextlib
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from relay import container


def option(args, name):
    prefix = '--' + name + '='
    for arg in args:
        if arg.startswith(prefix):
            return arg[len(prefix):]
    raise AssertionError('missing ' + name)


class FakeProcess:
    def __init__(self, output=b'', wait_error=None):
        self.stdout = io.BytesIO(output)
        self.wait_error = wait_error
        self.wait_timeout = None
        self.killed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def wait(self, timeout=None):
        self.wait_timeout = timeout
        if self.wait_error is not None:
            raise self.wait_error
        return 0

    def kill(self):
        self.killed = True

    def poll(self):
        return 0


class ResourceFlagTest(unittest.TestCase):
    def test_defaults_are_unchanged(self):
        args = container.flags(('abcd', 'task'), Path('/workcopy'), 'image')
        self.assertEqual(option(args, 'pids-limit'), '256')
        self.assertEqual(option(args, 'memory'), '1024m')
        self.assertEqual(option(args, 'memory-swap'), '1024m')
        self.assertEqual(option(args, 'cpus'), '1.5')
        self.assertIn('/tmp:rw,nosuid,nodev,size=384m,mode=1777', args)
        self.assertEqual(args[args.index('--network') + 1], 'none')
        self.assertIn('--read-only', args)
        self.assertIn('--cap-drop=ALL', args)
        self.assertIn('--security-opt=no-new-privileges', args)
        self.assertNotIn('--privileged', args)

    def test_cfg_overrides_resources(self):
        cfg = {'cpu_limit': 0.25, 'memory_mb': 512, 'pids_limit': 64,
               'tmp_mb': 128, 'verify_seconds': 45}
        args = container.flags(('abcd', 'task'), Path('/workcopy'), 'image',
                               Path('/gatecopy'), cfg)
        self.assertEqual(option(args, 'pids-limit'), '64')
        self.assertEqual(option(args, 'memory'), '512m')
        self.assertEqual(option(args, 'memory-swap'), '512m')
        self.assertEqual(option(args, 'cpus'), '0.25')
        self.assertIn('/tmp:rw,nosuid,nodev,size=128m,mode=1777', args)
        self.assertNotIn('--pids-limit=256', args)
        self.assertNotIn('--cpus=1.5', args)
        self.assertEqual(args[args.index('--network') + 1], 'none')

    def test_cfg_keeps_gate_and_work_isolation(self):
        cfg = {'cpu_limit': 2, 'memory_mb': 2048, 'pids_limit': 512, 'tmp_mb': 256}
        args = container.flags(('abcd', 'task'), Path('/workcopy'), 'image',
                               Path('/gatecopy'), cfg)
        self.assertIn('type=bind,src=/gatecopy,dst=/gate,readonly', args)
        self.assertIn('type=bind,src=/workcopy,dst=/work', args)
        self.assertEqual(args[-1], 'image')
        self.assertIn('--read-only', args)
        self.assertEqual(option(args, 'cpus'), '2')

    def test_invalid_resource_limits_are_rejected(self):
        bad = [{'cpu_limit': 0.1}, {'cpu_limit': 0.3}, {'cpu_limit': 8.25},
               {'memory_mb': 511}, {'pids_limit': 63}, {'tmp_mb': 63},
               {'verify_seconds': 9}, {'memory_mb': 512, 'tmp_mb': 512}]
        for extra in bad:
            cfg = dict(container.RESOURCE_DEFAULTS)
            cfg.update(extra)
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                container.flags(('abcd', 'task'), Path('/workcopy'), 'image', cfg=cfg)


class VerifyResourceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / 'work'
        self.work.mkdir()
        (self.work / 'a.py').write_text('x = 1\n')
        (self.work / 'sub').mkdir()

    def test_verify_passes_cfg_and_uses_verify_seconds(self):
        cfg = {'cpu_limit': 2.25, 'memory_mb': 2048, 'pids_limit': 512,
               'tmp_mb': 256, 'verify_seconds': 17}
        proc = FakeProcess()
        with patch.object(container.subprocess, 'Popen', return_value=proc) as popen:
            rc = container.verify(('abcd', 'task'), self.work, 'echo okay', 'image', cfg)
        self.assertEqual(rc, 0)
        self.assertEqual(proc.wait_timeout, 17)
        args = popen.call_args[0][0]
        self.assertEqual(option(args, 'cpus'), '2.25')
        self.assertEqual(option(args, 'memory'), '2048m')
        self.assertEqual(option(args, 'pids-limit'), '512')
        self.assertIn('/tmp:rw,nosuid,nodev,size=256m,mode=1777', args)
        self.assertEqual(args[args.index('--network') + 1], 'none')

    def test_verify_default_timeout_is_300(self):
        proc = FakeProcess()
        with patch.object(container.subprocess, 'Popen', return_value=proc) as popen:
            rc = container.verify(('abcd', 'task'), self.work, 'echo okay', 'image')
        self.assertEqual(rc, 0)
        self.assertEqual(proc.wait_timeout, 300)
        self.assertEqual(option(popen.call_args[0][0], 'cpus'), '1.5')

    def test_verify_timeout_uses_configured_limit(self):
        cfg = {'verify_seconds': 10}
        proc = FakeProcess(wait_error=subprocess.TimeoutExpired('docker', 10))
        with patch.object(container.subprocess, 'Popen', return_value=proc), \
             patch.object(container, 'stop') as stop:
            rc = container.verify(('abcd', 'task'), self.work, 'echo okay', 'image', cfg)
        self.assertEqual(rc, 124)
        self.assertEqual(proc.wait_timeout, 10)
        self.assertTrue(proc.killed)
        stop.assert_called_once_with(('abcd', 'task'))


class RunResourceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / 'work'
        self.work.mkdir()
        (self.work / 'a.py').write_text('x = 1\n')

    def test_run_passes_cfg_to_flags(self):
        cfg = dict(container.RESOURCE_DEFAULTS, image='image', session_seconds=60)
        cfg.update(cpu_limit=2.25, memory_mb=2048, pids_limit=512, tmp_mb=512,
                   verify_seconds=33)
        proc = FakeProcess()
        with patch.object(container, 'Gate', return_value=object()), \
             patch.object(container, 'serve', return_value=contextlib.nullcontext()), \
             patch.object(container, 'dialog', return_value=('done', 'DONE okay')), \
             patch.object(container, 'flags', wraps=container.flags) as flags_call, \
             patch.object(container.subprocess, 'Popen', return_value=proc) as popen, \
             patch.object(container.os, 'chown', return_value=None):
            result = container.run(None, ('abcd', 'task'), cfg, 'synthetic', self.work,
                                   self.root / 'gate', 'prompt')
        self.assertEqual(result, ('done', 'DONE okay'))
        self.assertEqual(flags_call.call_count, 1)
        self.assertIs(flags_call.call_args.args[4], cfg)
        args = popen.call_args.args[0]
        self.assertEqual(option(args, 'cpus'), '2.25')
        self.assertEqual(option(args, 'memory'), '2048m')
        self.assertEqual(option(args, 'pids-limit'), '512')
        self.assertIn('/tmp:rw,nosuid,nodev,size=512m,mode=1777', args)
        self.assertEqual(args[args.index('--network') + 1], 'none')


    def test_completed_handoff_closes_stdin_and_waits_for_docker(self):
        cfg = dict(container.RESOURCE_DEFAULTS, image='image', session_seconds=60)
        proc = FakeProcess()
        proc.stdin = io.BytesIO()
        proc.poll = lambda: 0 if proc.stdin.closed else None
        with patch.object(container, 'Gate', return_value=object()), \
             patch.object(container, 'serve', return_value=contextlib.nullcontext()), \
             patch.object(container, 'dialog', return_value=('handoff', 'HANDOFF checked')), \
             patch.object(container.subprocess, 'Popen', return_value=proc), \
             patch.object(container.os, 'chown'), patch.object(container, 'stop') as stop:
            result = container.run(None, ('abcd','task'), cfg, 'synthetic', self.work,
                                   self.root / 'gate','prompt')
        self.assertEqual(result, ('handoff','HANDOFF checked'))
        self.assertTrue(proc.stdin.closed)
        self.assertFalse(proc.killed)
        stop.assert_not_called()

    def test_network_error_allows_client_exit_without_changing_failure(self):
        cfg = dict(container.RESOURCE_DEFAULTS, image='image', session_seconds=60)
        proc = FakeProcess()
        proc.stdin = io.BytesIO()
        proc.poll = lambda: 0 if proc.stdin.closed else None
        error = ('blocked','transport_headers_failed')
        with patch.object(container, 'Gate', return_value=object()), \
             patch.object(container, 'serve', return_value=contextlib.nullcontext()), \
             patch.object(container, 'dialog', return_value=error), \
             patch.object(container.subprocess, 'Popen', return_value=proc), \
             patch.object(container.os, 'chown'), patch.object(container, 'stop') as stop:
            result = container.run(None, ('abcd','task'), cfg, 'synthetic', self.work,
                                   self.root / 'gate','prompt')
        self.assertEqual(result, error)
        self.assertTrue(proc.stdin.closed)
        stop.assert_not_called()

    def test_rejected_reply_allows_eof_and_only_forces_a_hung_client(self):
        cfg = dict(container.RESOURCE_DEFAULTS, image='image', session_seconds=60)
        key = ('abcd', 'task')
        for hangs in (False, True):
            proc = FakeProcess()
            proc.stdin = io.BytesIO()
            proc.poll = lambda: None if hangs or not proc.stdin.closed else 0
            waits = []

            def wait(timeout=None):
                self.assertTrue(proc.stdin.closed)
                waits.append(timeout)
                if hangs and timeout == 15:
                    raise subprocess.TimeoutExpired('synthetic', 15)
                return 137 if hangs else 0

            proc.wait = wait
            gate = SimpleNamespace(stop='usage_unknown')
            failure = ('blocked', 'usage_unknown')
            with self.subTest(hangs=hangs), patch.object(container, 'Gate', return_value=gate), \
                 patch.object(container, 'serve', return_value=contextlib.nullcontext()), \
                 patch.object(container, 'dialog', return_value=failure) as dialog, \
                 patch.object(container.subprocess, 'Popen', return_value=proc), \
                 patch.object(container.os, 'chown'), patch.object(container, 'stop') as stop:
                result = container.run(None, key, cfg, 'synthetic', self.work, self.root / 'gate', 'prompt')
                self.assertEqual(result, failure)
                self.assertEqual(waits, [15, 8])
                dialog.assert_called_once()
                if hangs:
                    stop.assert_called_once_with(key)
                else:
                    stop.assert_not_called()

    def test_nonzero_exit_cannot_be_presented_as_a_clean_handoff(self):
        cfg = dict(container.RESOURCE_DEFAULTS, image='image', session_seconds=60)
        proc = FakeProcess()
        proc.wait = lambda timeout=None: 1
        with patch.object(container, 'Gate', return_value=object()), \
             patch.object(container, 'serve', return_value=contextlib.nullcontext()), \
             patch.object(container, 'dialog', return_value=('handoff', 'HANDOFF checked')), \
             patch.object(container.subprocess, 'Popen', return_value=proc), \
             patch.object(container.os, 'chown'):
            result = container.run(None, ('abcd','task'), cfg, 'synthetic', self.work,
                                   self.root / 'gate','prompt')
        self.assertEqual(result, ('blocked','client_shutdown_failed'))


if __name__ == '__main__':
    unittest.main()
