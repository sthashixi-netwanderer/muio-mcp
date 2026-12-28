"""Native checks that need no desktop installation or downloaded model."""
import asyncio
import hashlib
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
import test_durable_jobs
import test_phase_two
from job_store import claim
from workspace import Model, Workspace, label, move_new, write


class PlatformTests(unittest.TestCase):
    def test_formulation_matches_upstream_on_every_host(self):
        path = test_bridge.ROOT / 'WebAPP/SOLVERs/model.v.5.7.txt'
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),
                         '8d4defee762a6604e666d7171a5c9e7326a6d409c7e991d9991d77fd50357df9')

    def test_case_insensitive_glob_excludes_run_metadata(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            view = root / 'view'
            view.mkdir()
            write(root/'genData.json', {'osy-scenarios': []})
            write(view/'resData.json', {'osy-cases': [{'Case': 'REF', 'Scenarios': []}]})
            write(view/'R.json', {'OV': {'REF': []}})
            with patch.object(Path, 'glob', return_value=list(view.iterdir())):
                self.assertEqual(list(Model(root).result_index()), [('REF', 'OV')])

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

    def test_worker_releases_slot_before_process_shutdown(self):
        # A submission between the last queue scan and process exit must be
        # able to claim this slot, even with a venv redirector on Windows.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'bridge').mkdir()
            (root / 'bridge/server.py').write_text('''
import os, sys, time
from pathlib import Path
import mcp
fd = int(sys.argv[-1])
if os.name == 'nt':
    import msvcrt
    fd = msvcrt.open_osfhandle(fd, os.O_RDWR | os.O_BINARY)
os.close(fd)
Path('released').touch()
end = time.monotonic() + 15
while not Path('done').exists() and time.monotonic() < end:
    time.sleep(.02)
''')
            import time
            lock = root / 'slot.lock'
            with claim(lock) as lease, patch('workspace.ROOT', root):
                worker = jobs._spawn(lease)
            try:
                deadline = time.monotonic() + 15
                while not (root / 'released').exists():
                    self.assertIsNone(worker.poll(), 'worker failed to start in the installed environment')
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.02)
                slot = claim(lock)
                self.assertIsNotNone(slot, 'another process retained the retiring worker slot')
                slot.close()
            finally:
                (root / 'done').touch()
                worker.wait(timeout=20)


class NativeStudy(unittest.IsolatedAsyncioTestCase):
    folder = test_durable_jobs.DurableJobs.folder
    until = test_durable_jobs.DurableJobs.until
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
            await self.error('set_run', run='ref', active=['SC_0'], expected_revision=self.rev)
            await self.error('branch_scenario', source_run='REF', name='Ref', expected_revision=self.rev)
            solved = await self.call('solve', run='REF', solver='cbc', expected_revision=self.rev)
            self.rev = solved['revision']
            await self.call('publish', name='Portable Study', expected_revision=self.rev)
            await self.error('publish', name='Portable Study', expected_revision=self.rev)
            await self.call('export_backup', name='Sample', expected_revision=self.rev)
            await self.call('close_model', expected_revision=self.rev)
            result = await self.call('import_backup', name='Sample')
            self.assertEqual(result['model'], 'Sample')
            self.assertTrue((await self.call('run_manifest', run='REF'))['saved_matches_current'])
            job = await self.call('submit_solve', runs=['REF'], solver='glpk', expected_revision=result['revision'],
                                  scheduled_at=test_durable_jobs.later(3))
        # No server connection remains to advance the queue or launch a replacement.
        batch = await self.until(job['job_id'], lambda state: state['status'] == 'completed', timeout=60)
        self.assertEqual(batch['attempt'], 1)
        self.assertAlmostEqual(batch['results'][0]['objective'], solved['objective'], places=5)
        # The record is committed before the worker's last queue scan. Windows
        # also keeps the inherited slot open until the venv launcher exits.
        root = self.folder(job['job_id']).parent
        async with asyncio.timeout(15):
            for name in ('slot-0.lock', 'dispatch.lock'):
                while (lease := claim(root / name)) is None:
                    await asyncio.sleep(.05)
                lease.close()
