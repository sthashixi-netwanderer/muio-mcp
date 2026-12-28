"""Job lifecycle tests with real profiles and a controllable solver boundary."""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import AsyncExitStack, chdir
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask, has_app_context

import bridge_platform
import experiments
import jobs
import server
import test_bridge
from workspace import LOCAL, ROOT, Workspace, read, write


def tools_for(solve):
    tools = SimpleNamespace()
    api = SimpleNamespace(workspace=server.workspace, current=server.current, app=Flask(__name__),
                          solve_model=solve, grid=server.grid, editable=server.editable, page=server.page,
                          tool=lambda fn: setattr(tools, fn.__name__, fn), Field=server.Field,
                          Offset=server.Offset, Limit=server.Limit, Result=server.Result)
    jobs.register(api)
    experiments.register(api)
    return tools


class Jobs(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(chdir(home))
        self.enterContext(patch.dict(os.environ, XDG_DATA_HOME=home))
        self.ws = Workspace()
        self.ws.catalogs = {'Parameters': {'R': [{'id': 'VC'}]}}
        self.addCleanup(server.current.reset, server.current.set(self.ws))
        source = LOCAL / 'source'
        (source / 'view').mkdir(parents=True)
        (source / 'res/REF/csv').mkdir(parents=True)
        scenario = {'ScenarioId': 'SC_0', 'Active': True}
        write(source / 'genData.json', {'osy-casename': 'Tiny', 'osy-scenarios': [scenario], 'osy-years': ['2025']})
        write(source / 'view/resData.json', {'osy-cases': [{'Case': r, 'Scenarios': [scenario]} for r in ['REF', 'ALT']]})
        write(source / 'view/R.json', {'OV': {'REF': [{'ObjectiveValue': -999}]}})
        write(source / 'R.json', {'VC': {'SC_0': [{'2025': 1}]}})
        self.ws.adopt(source)
        self.rev = self.ws.revision
        self.target = experiments.Target(parameter='VC', scenario='SC_0', row=0, column='2025')
        self.args = dict(expected_revision=self.rev, run='REF')
        self.inputs = [experiments.Distribution(target=self.target, low=1, high=4)]
        self.calls = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.addCleanup(self.drain)
        self.tools = tools_for(self.solve)

    def drain(self):
        self.release.set()
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if not any(j['status'] in ('running', 'queued', 'cancelling', 'pausing') for j in self.tools.list_jobs()['items']):
                return
            time.sleep(0.01)
        self.fail('workers still running')

    def solve(self, model, run, solver='cbc', revision=None):
        value = read(model.path / 'R.json')['VC']['SC_0'][0]['2025']
        self.calls.append((run, value, revision, has_app_context()))
        self.entered.set()
        if not self.release.wait(10):
            raise TimeoutError('test solver blocked')
        write(model.view / 'R.json', {'OV': {run: [{'ObjectiveValue': value}]}})
        return {'objective': value, 'run': run, 'manifest': {'model_revision': revision}}

    def test_preview_counts_planned_solves_and_estimates_from_saved_timing(self):
        manifests = self.ws.current / 'manifests'
        manifests.mkdir()
        write(manifests / 'REF.json', {'solver': 'cbc', 'status': 'optimal',
                                       'started_at': '2026-12-01T10:30:00+00:00',
                                       'finished_at': '2026-12-01T10:30:03+00:00'})
        mc = self.tools.monte_carlo(**self.args, inputs=self.inputs, samples=100, seed=123, preview=True)
        policy = self.tools.find_break_even(**self.args, target=self.target, low=0, high=8, goal=3,
                                           tolerance=1, preview=True)
        self.assertEqual((mc['planned_solves'], policy['planned_solves']), (100, 34))
        self.assertEqual(mc['estimated_seconds'], 300)
        self.assertGreater(mc['estimated_input_bytes'], 0)
        self.assertEqual(policy['estimated_trials'], 5)
        self.assertFalse(self.calls)
        self.assertEqual(read(self.ws.current / 'R.json')['VC']['SC_0'][0]['2025'], 1)

    def test_another_process_can_inspect_and_cancel_between_runs(self):
        self.release.clear()
        job = self.tools.submit_solve(['REF', 'ALT'], self.rev)
        self.assertTrue(self.entered.wait(3))
        other = subprocess.check_output([sys.executable, '-B', '-c', '''
import json, sys, server
from test_jobs_regression import tools_for, Workspace
ws = Workspace()
server.current.set(ws)
tools = tools_for(None)
job_id = sys.argv[1]
status = tools.job_status(job_id)['status']
listing = tools.list_jobs()['items'][0]['status']
print(json.dumps([status, listing, tools.cancel_job(job_id)['status'] if status == 'running' else None]))
''', job['job_id']], env=dict(os.environ, PYTHONPATH=str(ROOT / 'bridge')), timeout=9)
        self.assertEqual(json.loads(other), ['running', 'running', 'cancelling'])
        self.drain()
        status = self.tools.job_status(job['job_id'])
        self.assertEqual(status['status'], 'cancelled')
        self.assertEqual(self.calls, [('REF', 1, self.rev, True)])
        self.assertEqual(status['results'][0]['manifest']['model_revision'], self.rev)
        self.assertIn('REF', self.tools.job_logs(job['job_id'])['text'])
        self.assertEqual(self.ws.model().result('REF', 'OV')[0]['ObjectiveValue'], -999)

    def test_bounded_solve_workers_queue_one_input_copy_per_job(self):
        self.release.clear()
        submitted = [self.tools.submit_solve(['REF'], self.rev) for _ in range(4)]
        self.assertTrue(self.entered.wait(3))
        copies = [p for p in LOCAL.iterdir() if p != self.ws.current]
        self.assertEqual(len(copies), 4)
        self.assertFalse(any((p / 'view/R.json').exists() for p in copies))
        self.assertEqual(self.tools.job_status(submitted[-1]['job_id'])['status'], 'queued')
        self.tools.cancel_job(submitted[-1]['job_id'])
        self.drain()
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(list(LOCAL.iterdir()), [self.ws.current])

    def test_batch_and_synchronous_trials_pass_the_source_revision(self):
        self.tools.sensitivity_analysis(**self.args, target=self.target, values=[2])
        self.tools.batch_solve(['REF', 'ALT'], self.rev)
        self.assertEqual([c[2] for c in self.calls], [self.rev] * 3)

    def test_both_modes_keep_source_study_and_input_fingerprints(self):
        source = self.ws.model()
        fingerprints = bridge_platform.input_fingerprints(source, 'REF')
        args = dict(self.args, target=self.target, values=[5])
        sync = self.tools.sensitivity_analysis(**args)
        job = self.tools.sensitivity_analysis(**args, background=True)
        self.drain()
        done = self.tools.job_status(job['job_id'])
        self.assertEqual(done.get('study_id'), source.study_id)
        for result in (sync, self.tools.experiment(done['experiment_id'])):
            self.assertEqual(result['study_id'], source.study_id)
            self.assertEqual(result['manifest']['study_id'], source.study_id)
            self.assertEqual(result['input_fingerprints'], fingerprints)
            for name, value in fingerprints.items():
                self.assertEqual(result['manifest']['fingerprints'][name], value)

    def test_latin_hypercube_stratifies_uniform_and_triangular_inputs(self):
        write(self.ws.current / 'R.json', {'VC': {'SC_0': [{'2025': 1}, {'2025': 2}]}})
        inputs = [experiments.Distribution(target=self.target, low=0, high=1),
                  experiments.Distribution(target=self.target.model_copy(update={'row': 1}), low=0, high=1, mode=1)]
        args = dict(self.args, seed=17, inputs=inputs, samples=8, sampling='latin_hypercube')
        saved = self.tools.monte_carlo(**args)
        self.assertEqual(saved['sampling'], 'latin_hypercube')
        values = [row['values'] for row in saved['items']]
        self.assertEqual(sorted(int(8 * x) for x, _ in values), list(range(8)))
        self.assertEqual(sorted(int(8 * y * y) for _, y in values), list(range(8)))
        job = self.tools.monte_carlo(**args, background=True)
        self.drain()
        self.assertEqual(values, [row['values'] for row in self.tools.job_trials(job['job_id'])['items']])
        self.assertEqual(self.tools.job_status(job['job_id']).get('sampling'), 'latin_hypercube')

    def test_pause_resume_seeded_trials_without_an_open_model(self):
        self.release.clear()
        job = self.tools.monte_carlo(**self.args, inputs=self.inputs, samples=3, seed=123, background=True)
        key = job['job_id']
        self.assertTrue(self.entered.wait(3))
        self.ws.close()
        self.tools.pause_job(key)
        self.drain()
        paused = self.tools.job_status(key)
        self.assertEqual(paused['status'], 'paused')
        self.assertEqual(paused['progress']['completed'], 1)
        self.assertEqual(paused['progress']['total'], 3)
        trial = self.tools.job_trials(key)['items'][0]
        self.assertAlmostEqual(trial['values'][0], 1.15709079655)
        done = self.tools.resume_job(key, wait=True)
        self.assertEqual(done['status'], 'completed', done)
        self.assertEqual(done['seed'], 123)
        saved = self.tools.experiment(done['experiment_id'])
        self.assertEqual(saved['items'][0], trial)
        self.assertEqual(saved['model_revision'], self.rev)
        self.assertEqual([c[2:] for c in self.calls], [(self.rev, True)] * 3)
        self.assertEqual([round(c[1], 5) for c in self.calls], [1.15709, 1.26156, 2.22173])
        self.assertIsNone(self.ws.current)

    def test_retry_only_failed_sensitivity_trials(self):
        def fail_once(model, run, solver='cbc', revision=None):
            result = self.solve(model, run, solver, revision)
            if len(self.calls) == 2:
                raise ValueError('temporary failure')
            return result

        tools = tools_for(fail_once)
        job = tools.sensitivity_analysis(**self.args, target=self.target, values=[3, 1, 2], background=True)
        self.drain()
        key = job['job_id']
        first = tools.job_status(key)
        self.assertEqual(first['progress']['failed'], 1)
        self.assertIn('temporary failure', tools.job_trials(key, offset=1, limit=1)['items'][0]['error'])
        retried = tools.retry_job(key, wait=True)
        self.assertEqual(retried['status'], 'completed', retried)
        self.assertEqual([c[1] for c in self.calls], [3, 1, 2, 1])
        self.assertEqual(tools.experiment(first['experiment_id'])['summary']['failed'], 1)
        result = tools.experiment(retried['experiment_id'])
        self.assertEqual([row['trial'] for row in result['items']], [2, 3, 1])
        self.assertEqual(result['summary']['count'], 3)

    def test_solve_retry_is_bounded_and_does_not_repeat_completed_runs(self):
        def unreliable(model, run, solver='cbc', revision=None):
            result = self.solve(model, run, solver, revision)
            if run == 'ALT':
                raise OSError('transient read error')
            return result

        job = tools_for(unreliable).solve_batch(['REF', 'ALT'], self.rev, wait=True, max_retries=1)
        self.assertEqual(job['status'], 'failed')
        self.assertEqual([c[0] for c in self.calls], ['REF', 'ALT', 'ALT'])
        self.assertEqual(len(job['results']), 1)
        self.assertEqual(job['retries'], 1)

    def test_worker_launch_failure_is_terminal_and_visible(self):
        api = SimpleNamespace(profile=self.ws)
        with patch.object(jobs, 'dispatch', side_effect=OSError('worker launch failed')):
            result = jobs.submit(api, self.ws, ['REF'], self.rev, 'cbc', wait=True)
        self.assertEqual(result['status'], 'failed')
        self.assertIn('worker launch failed', result['error'])
        self.assertFalse((self.ws.exchange/'jobs'/result['job_id']/'ready').exists())

    def test_worker_exits_before_claim_retries_once(self):
        api = SimpleNamespace(profile=self.ws)
        with patch.object(jobs, 'dispatch'):
            result = jobs.submit(api, self.ws, ['REF'], self.rev, 'cbc')
        worker = SimpleNamespace(wait=lambda: 1)
        with patch.object(jobs, 'dispatch') as launch:
            jobs._watch(worker, self.ws, True)
            launch.assert_called_once_with(self.ws, retry=False)
            jobs._watch(worker, self.ws, False)
        self.assertEqual(self.tools.job_status(result['job_id'])['status'], 'failed')

    def test_lost_embedded_queue_owner_is_interrupted(self):
        folder = self.ws.exchange/'jobs'/('a'*24)
        folder.mkdir(parents=True)
        write(folder/'record.json', dict(job_id=folder.name, engine='embedded', status='queued', kind='experiment'))
        self.assertEqual(self.tools.job_status(folder.name)['status'], 'interrupted')

    def test_reconnect_skips_stale_interrupted_experiments_and_plain_solves(self):
        self.release.clear()
        key = self.tools.sensitivity_analysis(**self.args, target=self.target, values=[1, 2],
                                              background=True)['job_id']
        self.assertTrue(self.entered.wait(3))
        self.tools.pause_job(key)
        self.drain()
        folder = self.ws.exchange / 'jobs' / key
        state = read(folder / 'record.json')
        state.update(status='running')
        write(folder / 'record.json', state)
        write(folder / 'inputs/R.json', {})
        plain = self.tools.submit_solve(['REF'], self.rev, wait=True)
        path = self.ws.exchange / 'jobs' / plain['job_id'] / 'record.json'
        write(path, dict(read(path), status='running'))
        tools = tools_for(self.solve)
        stale = tools.job_status(key)
        self.assertEqual(stale['status'], 'interrupted')
        self.assertIn('snapshot', stale['recovery_error'])
        self.assertEqual(tools.job_status(plain['job_id'])['status'], 'interrupted')
        self.assertEqual(len(self.calls), 2)

    def test_recover_break_even_after_process_exit(self):
        subprocess.run([sys.executable, '-B', '-c', '''
import os, server, threading, experiments
from test_jobs_regression import tools_for, Workspace, LOCAL, read, write
ws = Workspace()
server.current.set(ws)
ws.catalogs = {'Parameters': {'R': [{'id': 'VC'}]}}
ws.adopt(LOCAL / 'source')
def solve(model, run, solver='cbc', revision=None):
    n = read(model.path / 'R.json')['VC']['SC_0'][0]['2025']
    if n == 8:
        os._exit(0)
    write(model.view / 'R.json', {'OV': {run: [{'ObjectiveValue': n}]}})
    return {'objective': n}
tools = tools_for(solve)
tools.find_break_even('REF', experiments.Target(parameter='VC', scenario='SC_0', row=0, column='2025'),
                      0, 8, 3, 0.01, ws.revision, background=True)
threading.Event().wait(5)
raise RuntimeError(tools.list_jobs())
'''], check=True, timeout=10, env=dict(os.environ, PYTHONPATH=str(ROOT / 'bridge')))
        stopped = self.tools.list_jobs()['items'][0]
        self.assertEqual(stopped['status'], 'interrupted')
        self.assertEqual(stopped['progress']['completed'], 1)
        done = self.tools.resume_job(stopped['job_id'], wait=True)
        self.assertEqual(done['status'], 'completed', done)
        self.assertEqual([c[1] for c in self.calls], [8, 4, 2, 3])
        self.assertEqual(self.tools.experiment(done['experiment_id'])['estimate'], 3)
        self.assertEqual(done['progress']['total'], 5)

    def test_listing_many_studies_fits_transport_and_keeps_logs_accessible(self):
        for i in range(12):
            path = self.ws.exchange / 'jobs' / f'{i:024x}'
            path.mkdir(parents=True)
            write(path / 'record.json', {'job_id': path.name, 'kind': 'experiment', 'status': 'completed',
                                         'logs': ['Finished trial 125: objective 52.5'] * 200})
        listing = self.tools.list_jobs()
        self.assertLess(len(json.dumps(listing)), 64000)
        self.assertEqual(listing['total'], 12)
        self.assertEqual(self.tools.job_logs(listing['items'][0]['job_id'])['total'], 200)

    def test_saved_trials_with_fingerprints_fit_transport_at_maximum_limit(self):
        path = self.ws.exchange / 'experiments' / ('f' * 24)
        path.mkdir(parents=True)
        rows = [dict(trial=i, values=[1.23456789012345] * 12, metric=7,
                     fingerprints={f'input_{j}_sha256': 'c' * 64 for j in range(6)}) for i in range(1, 101)]
        write(path / 'record.json', {'id': path.name, 'rows': rows})
        first = self.tools.experiment(path.name, limit=100)
        self.assertLess(len(json.dumps(first)), 64000)
        second = self.tools.experiment(path.name, limit=100, offset=first['next_offset'])
        self.assertEqual(first['items'] + second['items'], rows)

    def test_resume_rejects_changed_snapshot(self):
        self.release.clear()
        job = self.tools.sensitivity_analysis(**self.args, target=self.target, values=[1, 2], background=True)
        self.assertTrue(self.entered.wait(3))
        key = job['job_id']
        self.tools.pause_job(key)
        self.drain()
        path = self.ws.exchange / 'jobs' / key / 'inputs' / 'R.json'
        write(path, {'VC': {'SC_0': [{'2025': 40}]}})
        with self.assertRaisesRegex(ValueError, 'snapshot'):
            self.tools.resume_job(key, wait=True)
        self.assertEqual(self.tools.job_status(key)['status'], 'paused')


class BackgroundTransport(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_bridge.BridgeTest.asyncSetUp
    connect = test_bridge.BridgeTest.connect
    call = test_bridge.BridgeTest.call

    async def test_background_trial_with_real_cbc_and_closed_workspace(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            rev = (await self.call('open_model', name=test_bridge.DEMO))['revision']
            job = await self.call('sensitivity_analysis', background=True, run='REF', expected_revision=rev,
                                  target=dict(parameter='VC', scenario='SC_0', row=0, column='2020'), values=[1])
            await self.call('close_model', expected_revision=rev)
            for _ in range(150):
                job = await self.call('job_status', job_id=job['job_id'])
                if job['status'] not in ('running', 'queued'):
                    break
                await asyncio.sleep(0.2)
            self.assertEqual(job['status'], 'completed', job)
            self.assertEqual(job['summary']['count'], 1, job)
            saved = await self.call('experiment', experiment_id=job['experiment_id'])
            self.assertEqual(saved['manifest']['model_revision'], rev)
            self.assertTrue(saved['items'][0]['fingerprints']['results_sha256'])
