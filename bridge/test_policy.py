"""Policy and quality tools exercised through MCP against disposable XDG profiles."""
import json
import unittest
from contextlib import AsyncExitStack
from functools import wraps

import test_bridge


def session(test):
    # AnyIO requires the transport to close in the task that opened it.
    @wraps(test)
    async def wrapped(self):
        async with AsyncExitStack() as self.stack:
            await test(self)
    return wrapped


class PolicyTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_bridge.BridgeTest.asyncSetUp
    connect = test_bridge.BridgeTest.connect
    call = test_bridge.BridgeTest.call
    error = test_bridge.BridgeTest.error

    async def start(self, demo=False):
        await self.connect(self.stack)
        result = (await self.call('open_model', name=test_bridge.DEMO) if demo else
                  await self.call('create_model', name='Policy', start_year=2025, end_year=2027))
        self.rev = result['revision']

    async def edit(self, name, /, **kwargs):
        result = await self.call(name, expected_revision=self.rev, **kwargs)
        self.rev = result['revision']
        return result

    async def preview(self, kind, unit, trajectory, **kwargs):
        result = await self.call('preview_policy', kind=kind, unit=unit, trajectory=trajectory,
                                 scenario='SC_0', expected_revision=self.rev, **kwargs)
        self.assertEqual(result['revision'], self.rev)
        return result

    @session
    async def test_quality_uses_effective_inputs_and_pages_findings(self):
        folder = self.store / test_bridge.DEMO
        config = json.loads((folder / 'genData.json').read_text(encoding='utf-8-sig'))
        config['osy-tech'][0]['CapUnitId'] = ''
        config['osy-tech'][0]['OAR'] = []
        (folder / 'genData.json').write_text(json.dumps(config))
        data = json.loads((folder / 'RYE.json').read_text(encoding='utf-8-sig'))
        data['EP']['SC_0'][3]['2035'] = None
        (folder / 'RYE.json').write_text(json.dumps(data))
        await self.start(demo=True)
        await self.edit('edit_parameter', parameter='TAMinC', scenario='SC_0',
                        cells=[dict(row=0, column='2020', value=9999999)])
        report = await self.call('assess_model_quality', run='REF', limit=1)
        self.assertEqual(report['revision'], self.rev)
        self.assertEqual(report['next_offset'], 1)
        self.assertEqual(sum(report['counts'].values()), report['total'])
        for category, code in [('gaps', 'missing'), ('units', 'missing_unit'), ('defaults', 'catalog_default'),
                               ('assumptions', 'discount_rate'), ('connectivity', 'disconnected'),
                               ('diagnostics', 'bounds'), ('provenance', 'no_imports')]:
            page = await self.call('assess_model_quality', run='REF', category=category, limit=100)
            self.assertTrue(all(r['category'] == category for r in page['items']))
            self.assertIn(code, [r['code'] for r in page['items']])
            self.assertEqual(page['total'], report['counts'][category])
        override = await self.call('assess_model_quality', run='CO2TAX', category='gaps')
        self.assertFalse(any(r.get('parameter') == 'EP' for r in override['items']))
        await self.edit('edit_parameter', parameter='DRI', scenario='SC_0',
                        cells=[dict(row=0, column='TEC_bh0wr', value=0.125)])
        rates = await self.call('assess_model_quality', run='REF', category='assumptions', limit=100)
        self.assertTrue(any(r.get('value') == 0.125 and r['dimensions'] == {'TechId': 'TEC_bh0wr'}
                            for r in rates['items']))
        await self.error('assess_model_quality', run='unknown')

    @session
    async def test_review_bound_to_revision_and_runs_with_persistent_audit(self):
        await self.start(demo=True)
        args = dict(kind='carbon_price', unit='million USD/kTon', scenario='SC_b9q17',
                    emission_id='EMI_6ku9o', trajectory={'2033': 0.04, '2035': 0.08})
        old = self.rev
        preview = await self.call('preview_policy', expected_revision=old, **args)
        self.assertEqual(preview['affected_runs'], ['CO2TAX'])
        self.assertEqual(preview['affected'], 3)
        self.assertAlmostEqual(preview['changes'][1]['after'], 0.06)
        self.assertEqual(preview['changes'][2]['before'], 0.039)
        self.assertEqual((await self.call('parameter', parameter='EP', scenario='SC_b9q17'))['items'][3]['2035'], 0.039)
        await self.error('apply_policy', policy_id=preview['policy_id'], expected_revision=old, justification=' ')
        result = await self.edit('apply_policy', policy_id=preview['policy_id'], justification='Tax stress test')
        self.assertNotEqual(self.rev, old)
        self.assertEqual(result['updated'], 3)
        tax = await self.call('effective_parameter', parameter='EP', run='CO2TAX', row=3, column='2034')
        self.assertAlmostEqual(tax['items'][0]['value'], 0.06)
        self.assertFalse(next(r for r in (await self.call('list_runs'))['items'] if r['run'] == 'CO2TAX')['has_report'])
        self.assertEqual((await self.call('results', run='REF', variable='TCA'))['items'][0]['2020'], 473.04)
        await self.error('apply_policy', policy_id=preview['policy_id'], expected_revision=self.rev, justification='Repeat')
        await self.error('preview_policy', expected_revision=old, **args)
        await self.edit('publish', name='Audited')
        await self.edit('close_model')
        await self.call('open_model', name='Audited')
        saved = (await self.call('policy_history'))['items'][0]
        self.assertEqual(saved['justification'], 'Tax stress test')
        self.assertEqual(saved['previous_revision'], old)
        page = await self.call('policy_changes', policy_id=preview['policy_id'], offset=2, limit=1)
        self.assertEqual(page['items'][0]['after'], 0.08)
        self.assertEqual(test_bridge.digest(self.store / test_bridge.DEMO), self.original)

    @session
    async def test_invalid_targets_shadowing_and_stale_previews(self):
        await self.start(demo=True)
        args = dict(kind='emissions_cap', scenario='SC_0', emission_id='EMI_0', trajectory={'2035': 10}, unit='kTon')
        for bad in [dict(emission_id='CO2'), dict(unit='ton'), dict(technology_id='TEC_0'),
                    dict(trajectory={'2040': 1}), dict(trajectory={'2030': -1}), dict(trajectory={'2030': True}),
                    dict(scenario='CO2TAX')]:
            await self.error('preview_policy', expected_revision=self.rev, **(args | bad))
        staged = await self.call('preview_policy', expected_revision=self.rev, **args)
        self.assertEqual(staged['changes'][0]['parameter'], 'AEL')
        base = await self.preview('carbon_price', 'million USD/kTon', {'2035': 0.09}, emission_id='EMI_6ku9o')
        self.assertNotIn('CO2TAX', base['affected_runs'])
        self.assertIn('REF', base['affected_runs'])
        await self.edit('describe_model', description='Other changes')
        await self.error('apply_policy', expected_revision=self.rev, policy_id=staged['policy_id'], justification='Stale')
        self.assertEqual((await self.call('policy_history'))['total'], 0)

    @session
    async def test_inactive_policy_is_audited_and_preserves_all_results(self):
        await self.start(demo=True)
        sid = (await self.edit('add_scenario', name='Future'))['scenario_id']
        args = dict(kind='emissions_cap', scenario=sid, emission_id='EMI_0', trajectory={'2035': 10}, unit='kTon')
        staged = await self.call('preview_policy', expected_revision=self.rev, **args)
        self.assertEqual(staged['affected_runs'], [])
        self.assertTrue(staged['warnings'])
        await self.edit('apply_policy', policy_id=staged['policy_id'], justification='Future scenario')
        self.assertEqual((await self.call('results', run='REF', variable='TCA'))['items'][0]['2020'], 473.04)
        await self.edit('set_run', run='Future', active=['SC_0', sid])
        q = await self.call('assess_model_quality', run='Future', category='provenance')
        self.assertTrue(any(i.get('policy_id') == staged['policy_id'] for i in q['items']))
        await self.error('preview_policy', expected_revision=self.rev, **args)

    @session
    async def test_capacity_activity_demand_fuel_and_efficiency(self):
        await self.start()
        fuel = (await self.edit('add_commodity', code='FUEL', unit='PJ', balance='An'))['id']
        power = (await self.edit('add_commodity', code='POWER', unit='PJ'))['id']
        supply, plant = [(await self.edit('add_technology', code=code, capacity_unit='GW', activity_unit='PJ'))['id']
                         for code in ('SUPPLY', 'PLANT')]
        for tech, target, relation, value in [(supply, fuel, 'OAR', 1), (plant, fuel, 'IAR', 3), (plant, power, 'OAR', 1)]:
            await self.edit('connect_technology', technology=tech, target=target, relation=relation, value=value)
        for kind, parameter in [('capacity_min', 'TAMinC'), ('capacity_max', 'TAMaxC'),
                                ('new_capacity_min', 'TAMinCI'), ('new_capacity_max', 'TAMaxCI')]:
            plan = await self.preview(kind, 'GW', {'2025': 1, '2027': 4}, technology_id=plant, interpolation='step')
            self.assertEqual([c['after'] for c in plan['changes']], [1, 1, 4])
            self.assertEqual(plan['changes'][0]['parameter'], parameter)
        plan = await self.preview('phaseout', 'PJ', {'2026': 0}, technology_id=plant)
        self.assertEqual([(c['parameter'], c['column'], c['after']) for c in plan['changes']],
                         [('TAU', '2026', 0), ('TAU', '2027', 0)])
        plan = await self.preview('demand', 'PJ', {'2026': 4}, commodity_id=fuel, demand_parameter='AAD')
        self.assertEqual(plan['changes'][0]['parameter'], 'AAD')
        plan = await self.preview('fuel_price', 'million USD/PJ', {'2026': 5}, technology_id=supply,
                                  commodity_id=fuel, mode_id=1)
        self.assertEqual(plan['changes'][0]['parameter'], 'VC')
        plan = await self.preview('efficiency', 'fraction', {'2026': 0.5}, technology_id=plant,
                                  commodity_id=fuel, mode_id=1)
        self.assertEqual(plan['changes'][0]['parameter'], 'IAR')
        self.assertEqual(plan['changes'][0]['after'], 2)
        for kind, unit, fields in [('efficiency', 'fraction', dict(technology_id=plant, commodity_id=fuel, mode_id=1)),
                                   ('phaseout', 'PJ', dict(technology_id=plant)),
                                   ('demand', 'PJ', dict(commodity_id=fuel, demand_parameter='SAD')),
                                   ('fuel_price', 'million USD/PJ', dict(technology_id=plant, commodity_id=power, mode_id=1))]:
            await self.error('preview_policy', scenario='SC_0', kind=kind, unit=unit, expected_revision=self.rev,
                             trajectory={'2026': 2}, **fields)

    @session
    async def test_renewable_inequality_uses_production_and_changes_dispatch(self):
        await self.start()
        power = (await self.edit('add_commodity', code='ELC', unit='PJ', balance='An'))['id']
        gas, sun = [(await self.edit('add_technology', code=code, capacity_unit='PJ', activity_unit='PJ'))['id']
                    for code in ('GAS', 'SUN')]
        for tech, ratio in [(gas, 1), (sun, 2)]:
            await self.edit('connect_technology', technology=tech, target=power, relation='OAR', value=ratio)
        for param, row, value in [('AAD', 0, 4), ('VC', 0, 1), ('VC', 1, 6)]:
            await self.edit('edit_parameter', parameter=param, scenario='SC_0',
                            cells=[dict(row=row, column=str(y), value=value) for y in range(2025, 2028)])
        constraint = (await self.edit('add_constraint', code='RE', technologies=[gas, sun]))['id']
        args = dict(kind='renewable_share', scenario='SC_0', constraint_id=constraint, renewable_technologies=[sun],
                    commodity_id=power, unit='fraction', trajectory={'2025': 0.25, '2027': 0.75})
        staged = await self.call('preview_policy', expected_revision=self.rev, **args)
        page = await self.call('policy_changes', policy_id=staged['policy_id'])
        values = {c['dimensions']['TechId']: c['after'] for c in page['items'] if c['column'] == '2027'}
        self.assertEqual(values, {gas: 0.75, sun: -0.5})
        await self.edit('apply_policy', policy_id=staged['policy_id'], justification='Generation mandate')
        await self.edit('solve', run='REF')
        output = await self.call('results', variable='TATABM', run='REF')
        solar = next(row for row in output['items'] if row['Tech'] == 'SUN')
        self.assertEqual([solar[str(y)] for y in range(2025, 2028)], [0.5, 1, 1.5])
        for bad in [dict(renewable_technologies=[gas, sun]), dict(trajectory={'2026': 1.5}),
                    dict(renewable_technologies=['SUN'])]:
            await self.error('preview_policy', expected_revision=self.rev, **(args | bad))
        await self.edit('edit_parameter', parameter='CAM', scenario='SC_0', cells=[dict(row=0, column='2025', value=7)])
        await self.error('preview_policy', expected_revision=self.rev, **(args | {'trajectory': {'2025': 0.4}}))
        await self.edit('edit_parameter', parameter='CCM', scenario='SC_0', cells=[dict(row=0, column='2026', value=1)])
        await self.error('preview_policy', expected_revision=self.rev, **(args | {'trajectory': {'2026': 0.4}}))

    @session
    async def test_calibration_excludes_missing_and_zero_percentage_denominators(self):
        await self.start(demo=True)
        args = dict(variable='TCA', run='REF', technology_id='TEC_0', unit='PJ',
                    observations={'2019': 7, '2020': 0, '2021': 470})
        result = await self.call('historical_calibration', **args)
        self.assertEqual(result['matched'], 2)
        self.assertEqual(result['missing_years'], ['2019'])
        self.assertAlmostEqual(result['mae'], 238.04)
        self.assertAlmostEqual(result['rmse'], ((473.04**2 + 3.04**2) / 2)**0.5)
        self.assertAlmostEqual(result['mape_percent'], 100 * 3.04 / 470)
        self.assertEqual(result['revision'], self.rev)
        await self.error('historical_calibration', **(args | dict(unit='GW')))
