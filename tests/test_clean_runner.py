"""Clean-runner contract: no host Codex, no inherited environment.

These tests never start Docker.  They inspect the runtime definition and
exercise the pure bridge helpers against temporary directories.
"""
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from deploy import bridge

ROOT = Path(__file__).resolve().parents[1]


class RuntimeImageTest(unittest.TestCase):
    def setUp(self):
        self.dockerfile = (ROOT / 'deploy' / 'Dockerfile').read_text(encoding='utf-8')
        self.build = (ROOT / 'deploy' / 'build-image.sh').read_text(encoding='utf-8')

    def test_image_does_not_copy_host_binaries(self):
        self.assertNotIn('COPY ', self.dockerfile)
        self.assertNotIn('ADD ', self.dockerfile)
        self.assertNotIn('vendor', self.dockerfile.lower())
        self.assertIn('FROM ${PYTHON_BASE}', self.dockerfile)
        self.assertIn('ARG PYTHON_BASE=python:3.11-slim', self.dockerfile)
        self.assertIn('USER 65532:65532', self.dockerfile)
        self.assertIn('ENTRYPOINT ["python3", "-I", "/opt/relay/bridge.py"]', self.dockerfile)
        self.assertIn('/opt/codex', self.dockerfile)
        self.assertIn('/opt/relay', self.dockerfile)

    def test_build_script_never_uses_host_codex(self):
        self.assertNotIn('vendor', self.build)
        self.assertNotIn('node_modules', self.build)
        self.assertNotIn('cp ', self.build)
        self.assertIn('docker build --network none --pull=false', self.build)
        self.assertIn('python@sha256:', self.build)
        self.assertIn('PYTHON_BASE=$digest', self.build)
        self.assertIn('- < Dockerfile', self.build)

    def test_build_script_is_valid_shell(self):
        self.assertEqual(subprocess.run(['bash', '-n', str(ROOT / 'deploy' / 'build-image.sh')]).returncode, 0)


class ConfigTest(unittest.TestCase):
    def test_config_is_small_and_pinned(self):
        text = bridge.make_config('test-model', 34567)
        config = tomllib.loads(text)
        self.assertEqual(config['model'], 'test-model')
        self.assertEqual(config['model_provider'], 'relay')
        self.assertEqual(config['approval_policy'], 'never')
        self.assertEqual(config['sandbox_mode'], 'danger-full-access')
        self.assertGreater(config['model_auto_compact_token_limit'], 250000)
        self.assertEqual(config['approvals_reviewer'],'user')
        self.assertEqual(config['web_search'], 'disabled')
        self.assertIs(config['check_for_update_on_startup'], False)
        provider = config['model_providers']['relay']
        self.assertEqual(provider['base_url'], 'http://127.0.0.1:34567/v1')
        self.assertEqual(provider['wire_api'], 'responses')
        self.assertIs(provider['supports_websockets'], False)
        self.assertEqual(provider['request_max_retries'], 0)
        self.assertEqual(provider['stream_max_retries'], 0)
        self.assertNotIn('mcp_servers', config)

    def test_config_has_nothing_from_host(self):
        text = bridge.make_config('test-model', 34567)
        for forbidden in ('$HOME', '/root/', 'OPENAI_API_KEY', 'OTHER_SERVICE_TOKEN', 'private-plugin',
                          'skills', 'memories', 'history.sqlite', 'personality'):
            self.assertNotIn(forbidden, text)

    def test_empty_model_rejected(self):
        with self.assertRaises(ValueError):
            bridge.make_config('', 34567)
        with self.assertRaises(ValueError):
            bridge.make_config('x', 0)

    def test_optional_vision_mcp_is_reserved_but_inert(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / 'vision_mcp.py'
            helper.write_text('#!/usr/bin/env python3\n')
            text = bridge.make_config('m', 1234, vision_mcp=True, vision_mcp_path=helper)
            config = tomllib.loads(text)
            self.assertEqual(config['mcp_servers']['relay_vision']['command'], 'python3')
            self.assertIn('vision_mcp.py', config['mcp_servers']['relay_vision']['args'][1])
            self.assertEqual(bridge.make_config('m', 1234, vision_mcp=False, vision_mcp_path=helper), bridge.make_config('m', 1234))
            self.assertNotIn('mcp_servers', tomllib.loads(bridge.make_config('m', 1234, vision_mcp=True, vision_mcp_path=Path(tmp) / 'missing.py')))
            link = Path(tmp) / 'link.py'
            os.symlink(helper, link)
            self.assertNotIn('mcp_servers', tomllib.loads(bridge.make_config('m', 1234, vision_mcp=True, vision_mcp_path=link)))


class EnvironmentTest(unittest.TestCase):
    def test_child_environment_is_allowlisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, {'OPENAI_API_KEY': 'sk-secret', 'OTHER_SERVICE_TOKEN': 'secret',
                                         'CODEX_HOME': '/home/example/.codex'}, clear=False):
                env = bridge.child_environment(root / 'home', root / 'codex', root / 'tmp')
            self.assertEqual(set(env), {'PATH', 'HOME', 'CODEX_HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'TERM', 'NO_COLOR'})
            self.assertNotIn('sk-secret', str(env))
            self.assertNotIn('/home/example/.codex', str(env))
            self.assertEqual(env['HOME'], str(root / 'home'))
            self.assertEqual(env['CODEX_HOME'], str(root / 'codex'))
            self.assertEqual(env['TMPDIR'], str(root / 'tmp'))

    def test_each_start_gets_fresh_private_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = bridge.make_state_base(tmp)
            second = bridge.make_state_base(tmp)
            self.assertNotEqual(first['root'], second['root'])
            for state in (first, second):
                self.assertEqual(stat.S_IMODE(state['root'].stat().st_mode), 0o700)
                for key in ('home', 'codex_home', 'temp'):
                    self.assertTrue(state[key].is_dir())
                    self.assertEqual(stat.S_IMODE(state[key].stat().st_mode), 0o700)
                self.assertEqual(state['codex_home'], state['home'] / '.codex')

    def test_version_probe_and_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / 'codex'
            script.write_text('#!/bin/sh\necho "codex-cli 0.180.0"\n')
            script.chmod(0o755)
            env = bridge.child_environment(root / 'h', root / 'c', root / 't')
            self.assertEqual(bridge.probe_codex_version(script, env, '0.180.0'), '0.180.0')
            self.assertEqual(bridge.parse_codex_version('codex 1.2.3'), '1.2.3')
            with self.assertRaises(ValueError):
                bridge.parse_codex_version('no version here')
            with self.assertRaises(RuntimeError):
                bridge.probe_codex_version(script, env, '1.0.0')

    def test_startup_environment_contract_is_documented(self):
        text = (ROOT / 'deploy' / 'update-README.md').read_text(encoding='utf-8')
        for needle in ('RELAY_MODEL', 'RELAY_CODEX_VERSION', 'RELAY_VISION_MCP', 'codex_dir',
                       'bridge_path', '/opt/codex', '/opt/relay/bridge.py'):
            self.assertIn(needle, text)


if __name__ == '__main__':
    unittest.main()
