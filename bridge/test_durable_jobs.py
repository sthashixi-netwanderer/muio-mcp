"""Detached workers, exercised over real stdio on disposable profiles."""
import asyncio
import json
import os
import signal
import time
import unittest
from contextlib import AsyncExitStack
from datetime import datetime, timedelta, timezone

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import test_bridge


def later(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


class DurableJobs(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_bridge.BridgeTest.asyncSetUp
    call = test_bridge.BridgeTest.call
    error = test_bridge.BridgeTest.error

    async def connect(self, stack):
        params = StdioServerParameters(**test_bridge.launcher(), cwd=self.home,
                                       env={'XDG_DATA_HOME': str(self.home), 'MUIO_JOB_WORKERS': '1'})
        streams = await stack.enter_async_context(stdio_client(params))
        self.client = await stack.enter_async_context(ClientSession(*streams))
        await self.client.initialize()
        return (await self.call('open_model', name=test_bridge.DEMO))['revision']

    def folder(self, key):
        return self.home / 'muio/bridge/jobs' / key

    async def until(self, key, condition, timeout=45):
        # Deliberately don't call an MCP tool: no client should be needed for progress.
        path = self.folder(key) / 'record.json'
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            record = json.loads(path.read_text())
            if condition(record):
                return record
            if record['status'] in ('interrupted', 'failed', 'completed', 'cancelled', 'paused'):
                self.fail(record)
            await asyncio.sleep(.05)
        self.fail(record)

    async def experiment(self, revision, values):
        return (await self.call('sensitivity_analysis', background=True, run='REF', expected_revision=revision,
                                target=dict(parameter='VC', scenario='SC_0', row=0, column='2020'),
                                values=values))['job_id']

    async def test_cbc_finishes_after_stdio_exits_without_reconnect(self):
        async with AsyncExitStack() as stack:
            rev = await self.connect(stack)
            key = await self.experiment(rev, [1, 2])
        done = await self.until(key, lambda r: r['status'] == 'completed')
        self.assertEqual(done['summary']['count'], 2)
        self.assertEqual(done['attempt'], 1)
        self.assertFalse((self.folder(key) / 'inputs').exists())
        self.assertEqual(test_bridge.digest(self.store / test_bridge.DEMO), self.original)

    async def test_cross_server_limit_queue_controls_eta_and_cache(self):
        async with AsyncExitStack() as stack:
            rev = await self.connect(stack)
            first = self.client
            other = await self.connect(stack)
            second = self.client
            self.client = first
            key = await self.experiment(rev, list(range(1, 9)))
            await self.until(key, lambda r: r['status'] == 'running')
            self.client = second
            batch = await self.call('solve_batch', runs=['REF'], expected_revision=other)
            await self.until(key, lambda r: r['progress']['completed'] > 0)
            live = await self.call('job_status', job_id=key)
            self.assertGreater(live['eta_seconds'], 0)
            self.assertEqual(live['resources']['max_workers'], 1)
            self.assertGreater(live['resources']['snapshot_bytes'], 0)
            self.assertEqual((await self.call('job_status', job_id=batch['job_id']))['status'], 'queued')
            await self.call('pause_job', job_id=key)
            await self.until(key, lambda r: r['status'] == 'paused')
            solved = await self.until(batch['job_id'], lambda r: r['status'] == 'completed')
            self.assertAlmostEqual(solved['results'][0]['objective'], -24729.92171361, places=5)
            cached = await self.call('submit_solve', runs=['REF'], expected_revision=other, wait=True, use_cache=True)
            self.assertEqual(cached['cached_from'], batch['job_id'])
            self.assertEqual(cached['results'], solved['results'])
            self.client = first
            fresh = await self.call('submit_solve', runs=['REF'], expected_revision=rev, wait=True, use_cache=True)
            self.assertNotIn('cached_from', fresh)
            self.assertEqual(fresh['results'][0]['manifest']['model_revision'], rev)
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            self.assertEqual((await self.call('job_status', job_id=key))['status'], 'paused')

    async def test_scheduled_solve_rechecks_inputs_before_running(self):
        async with AsyncExitStack() as stack:
            rev = await self.connect(stack)
            args = dict(runs=['REF'], expected_revision=rev)
            await self.error('submit_solve', **args, scheduled_at='2026-12-31T01:02:03')
            cancel = await self.call('submit_solve', **args, scheduled_at=later(600))
            stopped = await self.call('cancel_job', job_id=cancel['job_id'])
            self.assertEqual(stopped['status'], 'cancelled')
            scheduled = later(3)
            key = (await self.call('submit_solve', **args, scheduled_at=scheduled))['job_id']
            (self.folder(key) / 'inputs/R.json').write_text('{}')
        failed = await self.until(key, lambda r: r['status'] == 'failed')
        self.assertGreaterEqual(datetime.fromisoformat(failed['started_at']), datetime.fromisoformat(scheduled))
        self.assertIn('snapshot', failed['error'])
        self.assertFalse(failed['results'])

    async def test_worker_death_and_two_reconnects_resume_one_copy(self):
        async with AsyncExitStack() as stack:
            rev = await self.connect(stack)
            key = await self.experiment(rev, [1, 2, 3, 4])
            live = await self.until(key, lambda r: r['progress']['completed'] >= 1)
            worker = live['resources']['worker_pid']
            self.assertNotEqual(worker, os.getpid())
            os.kill(worker, signal.SIGTERM if os.name == 'nt' else signal.SIGKILL)
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            await self.connect(stack)
            done = await self.until(key, lambda r: r['status'] == 'completed')
            self.assertEqual(done['attempt'], 2)
            self.assertEqual(done['trials']['1'], live['trials']['1'])
            self.assertEqual(done['summary']['count'], 4)
            self.assertEqual(sum('trial 1.' in line for line in done['logs']), 1)
            self.assertEqual(len(list((self.home / 'muio/bridge/experiments').glob('*/record.json'))), 1)
