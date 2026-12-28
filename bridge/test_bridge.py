"""Exercise the actual MCP transport, MUIO services and installed solvers."""
import asyncio
import hashlib
import json
import os
import shutil
import tempfile
import unittest
import zipfile
from contextlib import AsyncExitStack
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from setup import launcher


ROOT = Path(__file__).resolve().parents[1]
DEMO = 'CLEWs Demo'


def digest(folder):
    return {p.relative_to(folder): hashlib.sha256(p.read_bytes()).digest()
            for p in folder.rglob('*') if p.is_file()}


class BridgeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        BridgeTest.seed_demo(self)

    def seed_demo(self):
        self.store = self.home / 'muio/DataStorage'
        seed = ROOT / 'WebAPP/DataStorage'
        shutil.copytree(seed / DEMO, self.store / DEMO)
        for file in seed.glob('*.json'):
            shutil.copy(file, self.store)
        self.original = digest(self.store / DEMO)
        self.assertTrue((ROOT / 'bridge/run').is_file(), 'missing bridge launcher')

    async def connect(self, stack):
        params = StdioServerParameters(**launcher(), cwd=self.home,
                                       env={'XDG_DATA_HOME': str(self.home)})
        streams = await stack.enter_async_context(stdio_client(params))
        self.client = await stack.enter_async_context(ClientSession(*streams))
        await self.client.initialize()

    async def call(self, name, /, **args):
        reply = await self.client.call_tool(name, args)
        self.assertFalse(reply.isError, reply.content)
        self.assertIsInstance(reply.structuredContent, dict)
        return reply.structuredContent

    async def error(self, name, /, **args):
        reply = await self.client.call_tool(name, args)
        self.assertTrue(reply.isError, reply.content)
        return reply.content[0].text

    async def test_discovery_and_publication(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            tools = (await self.client.list_tools()).tools
            self.assertTrue(all(t.outputSchema for t in tools))
            by_name = {tool.name: tool for tool in tools}
            # Read-only tools advertise the hint so clients can auto-approve.
            self.assertTrue(by_name['inventory'].annotations.readOnlyHint)
            self.assertTrue(by_name['status'].annotations.readOnlyHint)
            self.assertFalse(by_name['close_model'].annotations.destructiveHint is False)
            state = await self.call('status')
            self.assertIsNone(state['open_model'])
            inventory = await self.call('inventory')
            self.assertIn('RYTCM', inventory['grids'])
            self.assertEqual(inventory['unmapped_routes'], [])
            self.assertIn(DEMO, (await self.call('list_models'))['items'])
            await self.error('open_model', name='../DataStorage')
            rev = (await self.call('open_model', name=DEMO))['revision']
            state = await self.call('status')
            self.assertEqual(state['open_model']['name'], DEMO)
            self.assertEqual(state['open_model']['revision'], rev)
            self.assertEqual((await self.call('configuration', section='osy-tech'))['items'][0]['Tech'], 'MINCOA')
            self.assertEqual((await self.call('metadata', group='R'))['items'][0]['id'], 'DR')
            self.assertIn('5.7', (await self.call('read_text', artifact='formulation'))['file'])
            await self.error('publish', name=DEMO, expected_revision=rev)
            await self.error('publish', name='../outside', expected_revision=rev)
            await self.error('publish', name='Study.v1', expected_revision=rev)
            rev = (await self.call('describe_model', description='Test study', expected_revision=rev))['revision']
            await self.call('publish', name='New Study', expected_revision=rev)
            await self.error('publish', name='New Study', expected_revision=rev)
        saved = json.loads((self.store / 'New Study/genData.json').read_text())
        self.assertEqual(saved['osy-casename'], 'New Study')
        self.assertEqual(saved['osy-desc'], 'Test study')
        self.assertEqual(digest(self.store / DEMO), self.original)
        if os.getenv('MUIO_TEST_APPIMAGE') == '1':
            check = await asyncio.create_subprocess_exec(
                'node', 'bridge/check-desktop.cjs', cwd=ROOT,
                env=dict(os.environ, XDG_DATA_HOME=str(self.home)))
            self.assertEqual(await check.wait(), 0)

    async def test_shared_transport_separates_chats(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            first = {'ai.opencode/sessionID': 'ses_one'}
            second = {'ai.opencode/sessionID': 'ses_two'}
            original = await self.client.call_tool('open_model', {'name': DEMO}, meta=first)
            self.assertFalse(original.isError)
            self.assertTrue((await self.client.call_tool('configuration', {}, meta=second)).isError)
            other = await self.client.call_tool('open_model', {'name': DEMO}, meta=second)
            self.assertFalse(other.isError)
            rev = original.structuredContent['revision']
            self.assertNotEqual(rev, other.structuredContent['revision'])
            self.assertFalse((await self.client.call_tool('close_model', {'expected_revision': rev}, meta=first)).isError)
            self.assertFalse((await self.client.call_tool('configuration', {}, meta=second)).isError)

    async def test_glpk_and_rollback(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            rev = (await self.call('open_model', name=DEMO))['revision']
            await self.error('solve', run='', expected_revision=rev)
            self.assertEqual((await self.call('results', run='REF', variable='OV'))['revision'], rev)
            result = await self.call('solve', run='REF', solver='glpk', expected_revision=rev)
            self.assertAlmostEqual(result['objective'], -24729.92171, places=4)
            self.assertFalse(result['tables'])
            await self.error('results', run='REF', variable='OV')
            self.assertIn('OPTIMAL', (await self.call('read_text', artifact='report', run='REF'))['text'])

    async def test_edits_and_validation(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            await self.call('open_model', name=DEMO)
            grid = await self.call('parameter', parameter='YS', scenario='SC_0', limit=1)
            edit = dict(parameter='YS', scenario='SC_0', expected_revision=grid['revision'])
            cell = dict(row=0, column='2020', value=0.5)
            await self.error('edit_parameter', **edit, cells=[dict(cell, value=None)])
            await self.error('edit_parameter', **edit, cells=[cell, dict(cell, column='TsId')])
            self.assertEqual((await self.call('parameter', parameter='YS', scenario='SC_0'))['items'][0]['2020'], 0.336)
            rev = (await self.call('edit_parameter', **edit, cells=[cell]))['revision']
            self.assertIn('stale', await self.error('edit_parameter', **edit, cells=[cell]))
            await self.error('results', run='REF', variable='OV')
            await self.error('read_text', artifact='data', run='REF')
            report = await self.call('validate', run='REF')
            self.assertFalse(report['valid'])
            self.assertIn(2, report['failed_checks'])
            await self.call('publish', name='Edited', expected_revision=rev)
        model = self.store / 'Edited'
        self.assertFalse((model / 'res/REF/results.txt').exists())
        self.assertEqual(json.loads((model / 'RYTs.json').read_text())['YS']['SC_0'][0]['2020'], 0.5)
        self.assertEqual(digest(self.store / DEMO), self.original)

    async def test_regenerate_and_solve(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            rev = (await self.call('open_model', name=DEMO))['revision']
            comparison = await self.call('compare_runs', left='REF', right='RETRG')
            self.assertAlmostEqual(comparison['delta'], 49.71244404)
            generated = await self.call('generate', run='REF', expected_revision=rev)
            self.assertNotEqual(generated['sha256'], self.original[Path('res/REF/data.txt')].hex())
            self.assertTrue(generated['changed'])
            # A second generate over identical inputs must keep the results and
            # report no change, instead of discarding them before hashing.
            self.assertTrue((await self.call('validate', run='REF'))['valid'])
            solved = await self.call('solve', run='REF', expected_revision=generated['revision'])
            self.assertAlmostEqual(solved['objective'], -24729.92171361, places=5)
            again = await self.call('generate', run='REF', expected_revision=solved['revision'])
            self.assertFalse(again['changed'])
            rows = await self.call('results', run='REF', variable='OV')
            self.assertEqual(rows['items'][0]['ObjectiveValue'], solved['objective'])
            self.assertTrue((await self.call('results', run='REF', variable='TCA'))['items'])
            await self.call('publish', name='Solved', expected_revision=rows['revision'])
        self.assertTrue((self.store / 'Solved/res/REF/csv/ObjectiveValue.csv').is_file())
        self.assertEqual(digest(self.store / DEMO), self.original)

    async def test_scenarios_views_and_backup(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            rev = (await self.call('open_model', name=DEMO))['revision']
            scenario = await self.call('add_scenario', name='Policy', expected_revision=rev)
            sid = scenario['scenario_id']
            run = await self.call('set_run', run='POL', active=['SC_0', 'SC_s1mu3', sid],
                                  expected_revision=scenario['revision'])
            runs = (await self.call('list_runs'))['items']
            self.assertEqual(runs[-1]['active'], ['SC_0', 'SC_s1mu3', sid])
            self.assertEqual(runs[0]['active'], ['SC_0'])
            edit = await self.call('edit_parameter', parameter='DR', scenario=sid,
                                   cells=[dict(row=0, column='value', value=0.08)], expected_revision=run['revision'])
            gen = await self.call('generate', run='POL', expected_revision=edit['revision'])
            text = await self.call('read_text', artifact='data', run='POL')
            self.assertIn('0.08', text['text'])
            view = (await self.call('views', variable='TCA'))['items'][0]
            saved = await self.call('save_view', variable='TCA', name='Copy', definition=json.loads(view['osy-viewdef']),
                                    expected_revision=gen['revision'])
            await self.call('export_backup', name='Backup', expected_revision=saved['revision'])
            listed = await self.call('list_backups')
            self.assertEqual([item['name'] for item in listed['items'] if item['name'] == 'Backup'], ['Backup'])
            self.assertGreater(listed['items'][-1]['bytes'], 0)
        with zipfile.ZipFile(self.home / 'muio/bridge/Invalid.zip', 'w') as archive:
            archive.writestr('WebAPP/DataStorage/Invalid/../../x', 'bad')
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            await self.error('import_backup', name='Invalid')
            await self.call('import_backup', name='Backup')
            self.assertEqual((await self.call('views', variable='TCA'))['items'][-1]['osy-viewname'], 'Copy')
            self.assertEqual((await self.call('parameter', parameter='DR', scenario=sid))['items'], [{'value': 0.08}])
        self.assertEqual(digest(self.store / DEMO), self.original)


if __name__ == '__main__':
    unittest.main()
