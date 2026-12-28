"""Check public bridge installation and documentation against local stdio."""
import os
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class PublicBridgeTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = dict(os.environ, HOME=str(self.home), XDG_DATA_HOME=str(self.home / 'data'),
                        UV_OFFLINE='1', UV_PYTHON_DOWNLOADS='never')

    def invoke(self, *args):
        return subprocess.run(args, cwd=self.home, env=self.env, text=True,
                              capture_output=True, timeout=60)

    def test_reference_matches_stdio(self):
        script = ROOT / 'bridge/generate_reference.py'
        self.assertTrue(script.is_file())
        result = self.invoke(sys.executable, '-B', script, '--check')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.home / 'data').exists())

    def test_check_existing_install_from_outside_checkout(self):
        result = self.invoke(sys.executable, ROOT / 'bridge/setup.py', '--check')
        self.assertEqual(result.returncode, 0, result.stderr)
        command = json.loads(result.stdout.splitlines()[-1])
        self.assertTrue(Path(command['command']).is_absolute())
        self.assertTrue(Path(command['command']).is_file())
        self.assertIsInstance(command['args'], list)
        self.assertIn('129 tools', result.stdout)
        self.assertFalse((self.home / 'data').exists())

    def test_refuse_redirected_or_unrelated_install_directory(self):
        root = self.home / 'test checkout'
        (root / 'bridge').mkdir(parents=True)
        setup = shutil.copy(ROOT / 'bridge/setup.py', root / 'bridge')
        target = root / ('.linux' if sys.platform.startswith('linux') else '.muio') / 'mcp-env'
        target.parent.mkdir()
        unrelated = self.home / 'unrelated'
        unrelated.mkdir()
        if sys.platform != 'win32':
            target.symlink_to(unrelated)
            result = self.invoke(sys.executable, setup)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('mcp-env', result.stderr)
            self.assertEqual(list(unrelated.iterdir()), [])
            target.unlink()
        target.mkdir()
        marker = target / 'keep'
        marker.write_text('unchanged')
        result = self.invoke(sys.executable, setup)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('mcp-env', result.stderr)
        self.assertEqual(marker.read_text(), 'unchanged')
