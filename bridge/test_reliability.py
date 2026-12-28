"""Cross-tool guarantees for snapshots, evidence and discovery."""
from contextlib import AsyncExitStack
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_bridge
import workspace
import bridge_platform
from experiments import Metric, measure


class Storage(unittest.TestCase):
    def test_pivot_integrity_per_run(self):
        source = test_bridge.ROOT / 'WebAPP/DataStorage' / test_bridge.DEMO
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp) / 'model'
            workspace.copy_inputs(source, private)
            path = private / 'view/R.json'
            data = workspace.read(source / 'view/R.json')
            workspace.write(path, data)
            model = workspace.Model(private)
            manifest = bridge_platform.build_manifest(model, 'REF', status='optimal', objective=1)
            bridge_platform.save_manifest(model, manifest)
            data['OV'].pop('RETRG')
            workspace.write(path, data)
            self.assertTrue(bridge_platform.current_manifest(model, 'REF', 'rev')['saved_matches_current'])
            data['OV']['REF'][0]['ObjectiveValue'] = 0
            workspace.write(path, data)
            self.assertEqual(bridge_platform.current_manifest(model, 'REF', 'rev')['status'], 'stale')

    def test_metric_scope_for_reports_and_trials(self):
        model = workspace.Model(test_bridge.ROOT / 'WebAPP/DataStorage' / test_bridge.DEMO)
        for name in ('PBT_y', 'TCA', 'ATE'):
            with self.assertRaisesRegex(ValueError, 'Incompatible'):
                measure(model, 'REF', Metric(variable=name, year=2020, aggregate='sum'))

    def test_lean_copy_and_cache_refresh(self):
        source = test_bridge.ROOT / 'WebAPP/DataStorage' / test_bridge.DEMO
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp) / 'model'
            self.assertTrue(hasattr(workspace, 'copy_inputs'))
            workspace.copy_inputs(source, private)
            self.assertTrue((private / 'res/REF/csv').is_dir())
            self.assertFalse((private / 'res/REF/results.txt').exists())
            self.assertFalse((private / 'view/R.json').exists())
            self.assertTrue((private / 'view/viewDefinitions.json').is_file())
            path = private / 'view/R.json'
            workspace.write(path, {'OV': {'REF': [{'ObjectiveValue': 1}]}})
            with patch('workspace.read', wraps=workspace.read) as track:
                model = workspace.Model(private)
                first = model.result('REF', 'OV')
                first[0]['ObjectiveValue'] = 99
                self.assertEqual(workspace.Model(private).result('REF', 'OV')[0]['ObjectiveValue'], 1)
                self.assertEqual(sum(c.args[0] == path for c in track.call_args_list), 1)
                workspace.write(path, {'OV': {'REF': [{'ObjectiveValue': 23}]}})
                self.assertEqual(model.result('REF', 'OV')[0]['ObjectiveValue'], 23)
                workspace.write(private / 'view/Rduplicate.json', workspace.read(path))
                with self.assertRaisesRegex(ValueError, 'ambiguous'):
                    model.result('REF', 'OV')


def with_model(test):
    async def run(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            rev = (await self.call('open_model', name=test_bridge.DEMO))['revision']
            await test(self, rev)
    return run


class Reliability(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_bridge.BridgeTest.asyncSetUp
    connect = test_bridge.BridgeTest.connect
    call = test_bridge.BridgeTest.call
    error = test_bridge.BridgeTest.error

    @with_model
    async def test_noop_and_selective_invalidation(self, rev):
        args = dict(parameter='DR', scenario='SC_0')
        self.assertEqual((await self.call('set_run', run='REF', active=['SC_0'], expected_revision=rev))['revision'], rev)
        preview = await self.call('preview_source', series='population', country='GHA', start=2020, end=2021)
        same = await self.call('transform_parameter', **args, operation='multiply', value=1, expected_revision=rev)
        self.assertEqual(same['revision'], rev)
        self.assertFalse(same['invalidates_outputs'])
        self.assertTrue(preview['request_id'])
        self.assertEqual((await self.call('edit_parameter', **args, cells=[dict(row=0, column='value', value=.05)],
                                          expected_revision=rev))['revision'], rev)
        changes = [dict(**args, operation='add', value=0.01), dict(**args, operation='set', value=.05)]
        self.assertEqual((await self.call('batch_edit', edits=changes, expected_revision=rev))['revision'], rev)
        response = await self.call('transform_parameter', parameter='EP', scenario='SC_b9q17', operation='set',
                                   columns=['2035'], value=.051, expected_revision=rev)
        self.assertIn('CO2TAX', response['affected_runs'])
        self.assertNotIn('REF', response['affected_runs'])
        await self.error('results', run='CO2TAX', variable='OV')
        await self.call('results', run='REF', variable='OV')
        await self.call('undo', expected_revision=response['revision'])
        await self.call('results', run='CO2TAX', variable='OV')

    @with_model
    async def test_manifest_freshness_and_solver_identity(self, rev):
        self.assertEqual((await self.call('run_manifest', run='REF'))['status'], 'unverified')
        solved = await self.call('solve', run='REF', expected_revision=rev)
        self.assertEqual(solved['manifest']['model_revision'], rev)
        self.assertRegex(solved['manifest']['solver_version'], r'^\d+\.\d+')
        current = await self.call('run_manifest', run='REF')
        self.assertEqual(current['status'], 'optimal')
        self.assertTrue(current['saved_matches_current'])
        await self.call('edit_parameter', parameter='DR', scenario='SC_0', expected_revision=solved['revision'],
                        cells=[dict(row=0, column='value', value=.081)])
        stale = await self.call('run_manifest', run='REF')
        self.assertEqual(stale['status'], 'stale')
        self.assertFalse(stale['saved_matches_current'])
        self.assertTrue(stale['requires_solve'])
        self.assertIsNone(stale['objective'])
        self.assertEqual(stale['previous_objective'], solved['objective'])

    @with_model
    async def test_external_pivot_change_blocked_on_reopen(self, rev):
        state = await self.call('run_manifest', run='REF')
        self.assertEqual((await self.call('results', run='REF', variable='OV'))['result_status'], 'unverified')
        await self.call('close_model', expected_revision=rev)
        case = self.store / test_bridge.DEMO
        state.update(status='optimal', objective=-24729.92171361)
        bridge_platform.save_manifest(workspace.Model(case), state)
        await self.call('open_model', name=test_bridge.DEMO)
        checked = await self.call('results', run='REF', variable='OV')
        self.assertEqual(checked['result_status'], 'optimal')
        await self.call('close_model', expected_revision=checked['revision'])
        path = case / 'view/R.json'
        table = workspace.read(path)
        table['OV']['REF'][0]['ObjectiveValue'] = 123
        workspace.write(path, table)
        await self.call('open_model', name=test_bridge.DEMO)
        self.assertIn('STALE_RESULTS', await self.error('results', run='REF', variable='OV'))
        await self.error('query_results', run='REF', variable='TCA')
        await self.error('export_dashboard', runs=['REF'])
        await self.error('export_report', runs=['REF'], formats=['json'])
        await self.call('results', run='RETRG', variable='OV')

    @with_model
    async def test_unrelated_experiment_excluded_from_report(self, rev):
        folder = self.home / 'muio/bridge/experiments' / ('7' * 24)
        folder.mkdir(parents=True)
        workspace.write(folder / 'record.json', {'id': folder.name, 'model': 'Unrelated', 'run': 'REF', 'name': 'Foreign'})
        exported = await self.call('export_report', runs=['REF'], formats=['json'])
        data = json.loads(next(Path(p) for p in exported['files'] if p.endswith('.json')).read_text())
        self.assertEqual(data['experiments'], [])
        self.assertEqual(data['rows'][0]['result_status'], 'unverified')
        state = await self.call('run_manifest', run='REF')
        info = {'id': folder.name, 'study_id': state['study_id'], 'run': 'REF', 'manifest': state,
                'name': 'Here', 'summary': {'count': 1}}
        workspace.write(folder / 'record.json', info)
        args = dict(runs=['REF'], formats=['json'], experiment_ids=[folder.name])
        matching = await self.call('export_report', **args)
        self.assertEqual(matching['payload']['experiments'][0]['name'], 'Here')
        state['fingerprints']['effective_inputs_sha256'] = 'changed'
        workspace.write(folder / 'record.json', info)
        await self.error('export_report', **args)

    @with_model
    async def test_experiment_statistics(self, rev):
        folder = self.home / 'muio/bridge/experiments' / ('9' * 24)
        folder.mkdir(parents=True)
        rows = [{'values': [a, 2], 'metric': 5-a} for a in (1, 2, 3, 4)] + [{'error': 'infeasible'}]
        workspace.write(folder / 'record.json', dict(id=folder.name, name='Monte Carlo', targets=[{}, {}], rows=rows))
        result = await self.call('experiment_statistics', experiment_id=folder.name, threshold=3)
        self.assertEqual(result['failed'], 1)
        self.assertEqual(result['percentiles']['50'], 2.5)
        self.assertEqual(result['fraction_at_or_above'], 0.5)
        self.assertAlmostEqual(result['sensitivity'][0]['spearman'], -1)
        self.assertIsNone(result['sensitivity'][1]['spearman'])

    @with_model
    async def test_discovery_and_environment(self, rev):
        tools = {t.name: t for t in (await self.client.list_tools()).tools}
        inventory = await self.call('inventory')
        self.assertEqual(set(tools), {name for action in inventory['actions'] for name in action['tools']})
        for name in ('inspect_model', 'effective_parameter', 'query_results', 'results', 'energy_balance'):
            self.assertTrue(tools[name].annotations.readOnlyHint, name)
        self.assertFalse(tools['edit_parameter'].annotations.readOnlyHint)
        self.assertTrue(tools['retrieve_data'].annotations.openWorldHint)
        self.assertIn('objective', tools['solve'].outputSchema['properties'])
        self.assertIn('items', tools['query_results'].outputSchema['properties'])
        for name, tool in tools.items():
            self.assertGreater(len(tool.outputSchema['properties']), 1, name)
        self.assertIn('job_id', tools['submit_solve'].outputSchema['properties'])
        self.assertIn('policy_id', tools['preview_policy'].outputSchema['properties'])
        self.assertIn('system_health', tools)
        health = await self.call('system_health')
        self.assertGreater(health['disk']['working_bytes'], 0)
        self.assertGreater(health['disk']['free_bytes'], 0)
        self.assertRegex(health['solvers']['cbc']['version'], r'^\d+\.\d+')
        self.assertTrue(health['catalogs']['Parameters'])
