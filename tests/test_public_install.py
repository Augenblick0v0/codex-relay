"""Offline checks for a portable, disabled-by-default distribution."""
from pathlib import Path
import stat
import subprocess
import tomllib
import unittest

from relay import guard, settings

ROOT = Path(__file__).resolve().parents[1]


class PublicInstallTests(unittest.TestCase):
    def test_clean_defaults(self):
        cfg = tomllib.loads((ROOT / "deploy/relay.toml").read_text())
        settings.validate(settings.extract(cfg))
        for name in ("enabled", "auto_start", "follow_platform", "ability_check"):
            self.assertIs(cfg[name], False)
        self.assertEqual(cfg["public_repositories"], [])
        self.assertEqual(cfg["image"], "sha256:" + "0"*64)
        self.assertEqual(cfg["model"], "your-model-id")
        self.assertFalse(guard.dispatch_enabled(dict(cfg, enabled=True)))
        self.assertTrue(guard.dispatch_enabled(dict(cfg, enabled=True, model="test-model")))

    def test_bootstrap_syntax(self):
        for name in ("install.sh", "web/install.sh", "build-image.sh", "pirten-browser-status", "codex-relay"):
            with self.subTest(name=name):
                path = ROOT / "deploy" / name
                self.assertTrue(path.stat().st_mode & stat.S_IXUSR)
                subprocess.run(["bash", "-n", str(path)], check=True)

    def test_login_is_local_and_opt_in(self):
        helper = ROOT / "deploy/pirten-browser-status"
        text = helper.read_text()
        self.assertIn("--login", text)
        self.assertIn("-localhost -no6 -noipv6 -rfbportv6 0 -rfbport 5909", text)
        self.assertIn("-passwdfile", text)
        self.assertNotIn("--no-sandbox", text)
        self.assertNotIn("--proxy-server", text)
        self.assertNotIn("--remote-debugging", text)
        # The helper refuses interactive mode over a pipe, before starting Chrome.
        result = subprocess.run(["bash", str(helper), "--login"], capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
