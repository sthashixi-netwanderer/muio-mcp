"""Exercise research workflows through the installed stdio client and isolated profiles."""
import unittest
import subprocess
import sys
import os
import tempfile
from pathlib import Path

import test_bridge
import test_metrics
from setup import BASE
from test_metrics import connected
from workspace import read, write


class ResearchTools(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))

    connect = test_bridge.BridgeTest.connect
    call = test_bridge.BridgeTest.call
    error = test_bridge.BridgeTest.error

    async def edit(self, tool, **args):
        result = await self.call(tool, expected_revision=self.rev, **args)
        self.rev = result['revision']
        return result.get('id')

    async def tiny(self):
        self.rev = (await self.call('create_model', name='Test', start_year=2025, end_year=2026))['revision']
        power = await self.edit('add_commodity', code='ELC', unit='PJ')
        carbon = await self.edit('add_emission', code='CO2', unit='kt')
        for code in ('GAS', 'SUN'):
            tech = await self.edit('add_technology', code=code, capacity_unit='PJ', activity_unit='PJ')
            await self.edit('connect_technology', technology=tech, target=power, relation='OAR', value=1)
            if code == 'GAS':
                await self.edit('connect_technology', technology=tech, target=carbon, relation='EAR', value=1)
        for param, row, value in [('AAD', 0, 4), ('VC', 0, 1), ('VC', 1, 3)]:
            await self.edit('edit_parameter', parameter=param, scenario='SC_0',
                            cells=[dict(row=row, column=y, value=value) for y in ('2025', '2026')])
        self.target = dict(parameter='AAD', scenario='SC_0', row=0, column='2025', through_year=2026)

    @connected
    async def test_calibration_holdout_and_apply(self):
        await self.tiny()
        observations = [dict(variable='PBT_y', year=y, filters={'Comm':'ELC'}, unit='PJ',
                             observed=v, validation=y == 2026) for y, v in [(2025, 6), (2026, 10)]]
        args = dict(run='REF', expected_revision=self.rev, parameters=[dict(target=self.target, low=2, high=10)],
                    observations=observations, budget=5)
        await self.error('preview_calibration', **dict(args, observations=[dict(observations[0], unit='GW')]))
        await self.error('preview_calibration', **dict(args, observations=[observations[0]]*2))
        plan = await self.call('preview_calibration', **args)
        self.assertEqual(plan['planned_solves'], 5)
        fit = await self.call('run_calibration', **args)
        self.assertEqual(fit['revision'], self.rev)
        self.assertEqual(fit['best']['values'], [6])
        self.assertAlmostEqual(fit['best']['training_loss'], 0)
        self.assertAlmostEqual(fit['best']['validation_loss'], 16)
        self.assertEqual((await self.call('parameter', parameter='AAD', scenario='SC_0'))['items'][0]['2025'], 4)
        key = dict(calibration_id=fit['calibration_id'])
        record = await self.call('calibration_results', **key)
        self.assertEqual(record['changes'][0]['after'], 6)
        await self.error('apply_calibration', **key, justification=' ', expected_revision=self.rev)
        await self.edit('apply_calibration', **key, justification='Metered demand')
        self.assertEqual((await self.call('parameter', parameter='AAD', scenario='SC_0'))['items'][0]['2026'], 6)
        self.assertEqual((await self.call('calibration_results', **key))['justification'], 'Metered demand')
        await self.error('apply_calibration', **key, justification='Repeat', expected_revision=self.rev)

    @connected
    async def test_refinement_and_finance(self):
        await self.tiny()
        args = dict(run='REF', scenario='SC_0', emission='CO2', low=0, high=8, budget=5, expected_revision=self.rev)
        preview = await self.call('adaptive_pareto', preview=True, **args)
        self.assertEqual(preview['planned_solves'], 5)
        result = await self.call('adaptive_pareto', **args)
        self.assertEqual(result['revision'], self.rev)
        self.assertEqual(sorted(r['emissions'] for r in result['items']), [0, 2, 4, 6, 8])
        self.assertEqual(len(result['frontier']), 5)
        self.assertEqual(result['diagnostics']['max_cap_interval'], 2)
        f = await self.call('project_finance', cash_flows=[-100, 110], unit='USD', discount_rate=0.1)
        self.assertAlmostEqual(f['irr'], .1)
        self.assertAlmostEqual(f['npv'], 0)
        self.assertEqual(f['payback_period'], 1)
        f = await self.call('project_finance', cash_flows=[-100, 230, -132], unit='USD', discount_rate=0)
        self.assertIsNone(f['irr'])
        financing = dict(debt_fraction=.6, debt_rate=.05, equity_rate=.1, tax_rate=.2)
        f = await self.call('project_finance', cash_flows=[-100, 106.4], unit='USD', financing=financing)
        self.assertAlmostEqual(f['wacc'], .064)
        self.assertAlmostEqual(f['npv'], 0)
        await self.error('project_finance', cash_flows=[-100, 100], unit='USD', financing=financing, discount_rate=.1)

    @connected
    async def test_input_pricing_and_allocation(self):
        test_bridge.BridgeTest.seed_demo(self)
        file = test_metrics.Metrics.fixture(self)
        tables = read(file)
        tables['UBT_y'] = {'REF':[dict(Tech='STGIN', Comm='ELC002', MoId=1, **{'2020':3.3})]}
        write(file, tables)
        await self.call('open_model', name=test_bridge.DEMO)
        args = dict(run='REF', indicator='LCOS', storage='PMPSRG', commodity='ELC002', allocation_fraction=.5)
        result = await self.call('levelized_cost', **args, input_prices={'ELC002':2})
        self.assertAlmostEqual(result['discounted_purchases'], 6)
        self.assertAlmostEqual(result['value'], (27+6)*.5/2)
        delivered = await self.call('levelized_cost', **args, delivery_loss=.2, subsidy_per_unit=.3,
                                    input_prices={'ELC002':{'2020':2,'2021':0}})
        self.assertAlmostEqual(delivered['value'], (27+6)*.5/1.6-.3)
        await self.error('levelized_cost', **args, input_prices={'ELC002':{'2020':2}})
        await self.error('levelized_cost', **args, input_prices={'unknown':2})

    @connected
    async def test_package_replays_selected_model_only(self):
        await self.tiny()
        await self.error('export_research_package', runs=['REF'], expected_revision=self.rev)
        await self.edit('solve', run='REF')
        await self.edit('set_run', run='CHECK', active=['SC_0'])
        await self.edit('solve', run='CHECK', solver='glpk')
        package = await self.call('export_research_package', runs=['REF','CHECK'], expected_revision=self.rev)
        root = Path(package['directory'])
        self.assertTrue((root/'model/genData.json').is_file())
        self.assertFalse((root/'model/provenance.json').exists())
        check = await self.call('verify_research_package', package_id=package['package_id'])
        self.assertTrue(check['valid'])
        check = await self.call('verify_research_package', package_id=package['package_id'], manifest_sha256='0'*64)
        self.assertEqual(check['mismatches'], ['study_manifest.json'])
        env = dict(os.environ, PATH=str(BASE/'bin') + os.pathsep + os.environ['PATH'])
        if sys.platform.startswith('linux'):
            env['LD_LIBRARY_PATH'] = str(BASE/'lib') + ':' + (os.getenv('LD_LIBRARY_PATH') or '/usr/lib')
        result = subprocess.run([sys.executable, 'reproduce.py', '--solve'], cwd=root, capture_output=True,
                                text=True, timeout=45, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('REF: reproduced', result.stdout)
        self.assertIn('CHECK: reproduced', result.stdout)
        (root/'model/genData.json').write_text('{}')
        check = await self.call('verify_research_package', package_id=package['package_id'])
        self.assertFalse(check['valid'])
        self.assertIn('model/genData.json', check['mismatches'])
        await self.error('verify_research_package', package_id='../other')

    @connected
    async def test_solver_crosscheck_and_nexus(self):
        await self.tiny()
        diagnostics = await self.call('solver_diagnostics', run='REF', expected_revision=self.rev, time_limit=15)
        self.assertTrue(diagnostics['agree'])
        self.assertGreater(diagnostics['constraints'], 0)
        self.assertGreater(diagnostics['binding'], 0)
        self.assertEqual(diagnostics['revision'], self.rev)
        await self.edit('solve', run='REF')
        accounts = [dict(name='Electricity', variable='PBT_y', filters={'Comm':'ELC'}, unit='PJ'),
                    dict(name='Carbon', variable='ATE', filters={'Emi':'CO2'}, unit='kt')]
        data = await self.call('nexus_analysis', runs=['REF'], accounts=accounts, denominator='Electricity')
        self.assertEqual(data['items'][0]['values'], {'Electricity':4,'Carbon':4})
        self.assertEqual(data['items'][0]['intensities']['Carbon'], 1)
        await self.error('nexus_analysis', runs=['REF'], accounts=[dict(accounts[0], unit='GW')])
        await self.error('nexus_analysis', runs=['REF'], accounts=[dict(accounts[0], filters={})])
        await self.edit('set_run', run='ALT', active=['SC_0'])
        await self.edit('solve', run='ALT')
        delta = await self.call('scenario_costs', runs=['REF','ALT'], emission='CO2')
        self.assertEqual(delta['items'][1]['delta']['net'], 0)

    @connected
    async def test_effective_demand_profiles_and_producers(self):
        await self.tiny()
        await self.edit('edit_parameter', parameter='SAD', scenario='SC_0', cells=[dict(row=0,column='2025',value=3)])
        await self.edit('edit_parameter', parameter='SDP', scenario='SC_0', cells=[dict(row=0,column='2025',value=.25)])
        await self.edit('edit_parameter', parameter='OAR', scenario='SC_0',
                        cells=[dict(row=i,column='2025',value=0) for i in range(2)])
        findings = (await self.call('assess_model_quality', run='REF', limit=100))['items']
        for code in ('demand_profile', 'no_positive_output'):
            self.assertEqual([r['column'] for r in findings if r['code']==code], ['2025'])
        classified = await self.call('diagnose_infeasibility', run='REF', limit=1)
        self.assertEqual(len(classified['confirmed']) + len(classified['potential']), 1)
        self.assertEqual(classified['confirmed_count'] + classified['potential_count'], classified['total'])
        result = await self.call('solver_diagnostics', run='REF', expected_revision=self.rev, time_limit=15)
        self.assertFalse(result['agree'])
        self.assertEqual(result['solvers']['cbc']['status'], 'infeasible')

    @connected
    async def test_branch_and_merge_conflicts(self):
        await self.tiny()
        for name, value in [('A', 1), ('B', 3)]:
            result = await self.call('branch_scenario', source_run='REF', name=name, expected_revision=self.rev)
            self.rev = result['revision']
            await self.edit('edit_parameter', parameter='AAD', scenario=result['scenario_id'],
                            cells=[dict(row=0, column='2025', value=value)])
        args = dict(left='A', right='B', name='Merged', expected_revision=self.rev)
        plan = await self.call('merge_scenarios', **args)
        self.assertEqual(plan['conflicts'], 1)
        await self.error('merge_scenarios', **args, apply=True)
        merged = await self.call('merge_scenarios', **args, apply=True, prefer='right')
        self.assertNotEqual(merged['revision'], self.rev)
        grid = await self.call('effective_parameter', parameter='AAD', run='Merged', row=0, column='2025')
        self.assertEqual(grid['items'][0]['value'], 3)

    @connected
    async def test_uncertainty_and_decisions(self):
        await self.tiny()
        inputs = [dict(target=self.target, low=2, high=6, distribution='normal', mean=4, sigma=1)]
        args = dict(run='REF', expected_revision=self.rev, inputs=inputs, samples=4, seed=22)
        await self.error('monte_carlo', **args, correlation=[[.4]])
        mc = await self.call('monte_carlo', **args)
        stats = await self.call('experiment_statistics', experiment_id=mc['id'], bootstrap=200)
        self.assertLess(stats['mean_ci95'][0], stats['mean_ci95'][1])
        sensitivity = await self.call('global_sensitivity', **args, method='morris')
        self.assertGreater(sensitivity['indices'][0]['mu_star'], 0)
        decisions = await self.call('decision_analysis', costs={'A':[1,10], 'B':[5,5]}, unit='USD')
        self.assertEqual(decisions['minimax_regret'], ['B'])
        self.assertEqual(decisions['evpi'], 2)
