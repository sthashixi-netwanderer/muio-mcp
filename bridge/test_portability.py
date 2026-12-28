"""Native checks that need no desktop installation or downloaded model."""
import os
import platform
import subprocess
import sys
import tempfile
import unittest
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import patch

import jobs
import test_bridge
import test_phase_two
from job_store import claim
from workspace import Workspace, label, move_new


class PlatformTests(unittest.TestCase):
    def test_native_profiles_and_explicit_override(self):
        home = Path.home()
        for system, base in [('Darwin', home/'Library/Application Support'),
                             ('Windows', home/'Local data'), ('Linux', home/'.local/share')]:
            with self.subTest(system=system), patch('platform.system', return_value=system), patch.dict(
                    os.environ, XDG_DATA_HOME='', LOCALAPPDATA=str(home/'Local data')):
                self.assertEqual(Workspace().home, base.resolve()/'muio')
                os.environ['XDG_DATA_HOME'] = str(home/'custom')
                self.assertEqual(Workspace().home, (home/'custom').resolve()/'muio')

    def test_worker_limit_without_linux_affinity(self):
        with patch.object(os, 'sched_getaffinity', None, create=True), patch('os.cpu_count', return_value=3), \
                patch.dict(os.environ, MUIO_JOB_WORKERS='8'):
            self.assertEqual(jobs.capacity(), 3)

    def test_reserved_names_are_never_published(self):
        for name in ('CON', 'nul', 'aux.txt', 'COM1', 'lpt9'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                label(name)

    def test_exclusive_move_and_process_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for is_dir in (False, True):
                a, b = root/'new', root/'existing'
                for path in (a, b):
                    path.mkdir() if is_dir else path.write_text('data')
                with self.assertRaises(FileExistsError):
                    move_new(a, b)
                self.assertTrue(a.exists() and b.exists())
                b.rmdir() if is_dir else b.unlink()
                move_new(a, b)
                self.assertFalse(a.exists())
                b.rmdir() if is_dir else b.unlink()
            lock = root/'worker.lock'
            cmd = [sys.executable, '-B', '-c', 'from job_store import claim; from pathlib import Path; '
                   'import sys; print(claim(Path(sys.argv[1])) is None)', str(lock)]
            def held():
                return subprocess.check_output(cmd, cwd=test_bridge.ROOT/'bridge', text=True).strip()
            with claim(lock):
                self.assertEqual(held(), 'True')
            self.assertEqual(held(), 'False')


class NativeStudy(unittest.IsolatedAsyncioTestCase):
    call = test_bridge.BridgeTest.call
    error = test_bridge.BridgeTest.error
    edit = test_phase_two.ResearchTools.edit

    async def test_native_stdio_solve_worker_and_roundtrip(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='muio test ')))
        async with AsyncExitStack() as stack:
            await test_bridge.BridgeTest.connect(self, stack)
            health = await self.call('system_health')
            self.assertEqual(health['platform'], platform.system())
            self.assertEqual(health['architecture'], platform.machine())
            self.assertEqual(Path(health['profile']), self.home.resolve()/'muio')
            self.assertTrue(health['exclusive_publish'])
            self.assertTrue(all(s['version'] for s in health['solvers'].values()), health)
            await test_phase_two.ResearchTools.tiny(self)
            solved = await self.call('solve', run='REF', solver='cbc', expected_revision=self.rev)
            self.rev = solved['revision']
            batch = await self.call('submit_solve', runs=['REF'], solver='glpk', expected_revision=self.rev, wait=True)
            self.assertEqual(batch['status'], 'completed', batch)
            self.assertAlmostEqual(batch['results'][0]['objective'], solved['objective'], places=5)
            await self.call('publish', name='Portable Study', expected_revision=self.rev)
            await self.error('publish', name='Portable Study', expected_revision=self.rev)
            await self.call('export_backup', name='Sample', expected_revision=self.rev)
            await self.call('close_model', expected_revision=self.rev)
            result = await self.call('import_backup', name='Sample')
            self.assertEqual(result['model'], 'Sample')
