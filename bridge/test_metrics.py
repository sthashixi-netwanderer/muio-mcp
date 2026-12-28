"""Research tools against isolated saved pivots and disposable CBC trials."""
import unittest
from contextlib import AsyncExitStack
from functools import wraps

import test_bridge
from workspace import grid_files, read, write


def connected(test):
    @wraps(test)
    async def run(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            await test(self)
    return run


class Metrics(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_bridge.BridgeTest.asyncSetUp
    connect = test_bridge.BridgeTest.connect
    call = test_bridge.BridgeTest.call
    error = test_bridge.BridgeTest.error

    async def open(self):
        return (await self.call('open_model', name=test_bridge.DEMO))['revision']

    def fixture(self):
        # Tiny, hand-checkable saved pivots in the temporary profile only.
        path = self.store / test_bridge.DEMO
        config = read(path / 'genData.json')
        config['osy-years'] = ['2020', '2021']
        write(path / 'genData.json', config)
        params = read(path / 'R.json')
        params['DR']['SC_0'][0]['value'] = 0.21
        write(path / 'R.json', params)
        tables = {}
        for variable, values in {'CI': (11, 0), 'AVOC': (0, 1.331), 'AFOC': (1.1, 0),
                                 'TEP': (0, 0), 'SV': (1.4641, 0)}.items():
            tables[variable] = {'REF': [{'Tech': code, '2020': values[0], '2021': values[1]}
                                       for code in ('PWRSOL', 'STGIN', 'STGOUT')]}
        for variable, value in [('CIS', 4), ('SVS', 1.4641)]:
            tables[variable] = {'REF': [{'Stg': 'PMPSRG', '2020': value, '2021': 0}]}
        tables['PBT_y'] = {'REF': [{'Tech': code, 'Comm': 'ELC002', 'MoId': 1, '2021': 2.662}
                                    for code in ('PWRSOL', 'STGOUT')]}
        for run, cost, emissions in [('REF', 10, 4), ('RETRG', 11, 3), ('CO2TAX', 11, 4), ('CLMCHG', 10, 4)]:
            tables.setdefault('OV', {})[run] = [{'ObjectiveValue': cost}]
            tables.setdefault('ATE', {})[run] = [{'Tech': 'GAS', 'Emi': 'CO2', '2020': emissions + 1, '2021': -1},
                                                  {'Tech': 'GAS', 'Emi': 'CO2EQ', '2020': 7, '2021': 8}]
        for file in grid_files(path / 'view'):
            file.unlink()
        write(path / 'view/R.json', tables)
        return path / 'view/R.json'

    @connected
    async def test_cash_flow_timing_and_output_scope(self):
        self.fixture()
        await self.open()
        args = dict(run='REF', technologies=['PWRSOL'])
        costs = await self.call('economic_breakdown', **args, limit=1)
        self.assertEqual(costs['unit'], 'million USD')
        self.assertEqual(costs['next_offset'], 1)
        self.assertAlmostEqual(costs['items'][0]['annual']['net'], 12.1)
        self.assertAlmostEqual(costs['totals']['discounted']['net'], 12)
        last = await self.call('economic_breakdown', **args, offset=1)
        self.assertAlmostEqual(last['items'][0]['discounted']['SV'], 1)
        for indicator in ('LCOE', 'LCOH'):
            result = await self.call('levelized_cost', **args, indicator=indicator, commodity='ELC002')
            self.assertEqual(result['unit'], 'million USD/PJ')
            self.assertAlmostEqual(result['discounted_output'], 2)
            self.assertAlmostEqual(result['value'], 6)
        storage = await self.call('levelized_cost', run='REF', indicator='LCOS', storage='PMPSRG', commodity='ELC002')
        self.assertAlmostEqual(storage['value'], 13.5)  # (2 * 12 + 4 - 1) / 2
        await self.error('levelized_cost', **args, indicator='LCOS', commodity='ELC002')
        await self.error('levelized_cost', **args, indicator='LCOE', commodity='ELC001')

    @connected
    async def test_missing_cost_and_zero_output_are_not_finite_estimates(self):
        file = self.fixture()
        tables = read(file)
        del tables['CI']['REF'][0]['2020']
        del tables['ATE']['REF'][0]['2020']
        tables['PBT_y']['REF'][1]['2021'] = 0
        write(file, tables)
        await self.open()
        await self.error('economic_breakdown', run='REF', technologies=['PWRSOL'])
        await self.error('pareto_frontier', runs=['REF', 'RETRG'], emission='CO2')
        zero = await self.call('levelized_cost', run='REF', indicator='LCOS', storage='PMPSRG', commodity='ELC002')
        self.assertIsNone(zero['value'])

    @connected
    async def test_frontier_keeps_ties_and_isolates_one_inventory(self):
        self.fixture()
        await self.open()
        result = await self.call('pareto_frontier', runs=['REF', 'RETRG', 'CO2TAX', 'CLMCHG'], emission='CO2')
        self.assertCountEqual(result['frontier'], ['REF', 'RETRG', 'CLMCHG'])
        rows = {row['run']: row for row in result['items']}
        self.assertEqual(rows['REF']['emissions'], 4)
        self.assertFalse(rows['CO2TAX']['nondominated'])
        await self.error('pareto_frontier', runs=['REF', 'REF'], emission='CO2')

    @connected
    async def test_demo_pivots_and_disposable_cap_trials(self):
        revision = await self.open()
        result = await self.call('economic_breakdown', run='REF')
        self.assertEqual(result['total'], 16)
        self.assertEqual(result['discount_rate'], 0.05)
        demo = await self.call('pareto_frontier', runs=['REF', 'RETRG'], emission='CO2')
        self.assertEqual(demo['emission_unit'], 'kTon')
        await self.call('close_model', expected_revision=revision)
        rev = (await self.call('create_model', name='Caps', start_year=2025, end_year=2026))['revision']

        async def edit(action, **kwargs):
            nonlocal rev
            reply = await self.call(action, expected_revision=rev, **kwargs)
            rev = reply['revision']
            return reply.get('id')

        power = await edit('add_commodity', code='ELC', unit='PJ')
        carbon = await edit('add_emission', code='CO2', unit='kt')
        for code in ('GAS', 'SUN'):
            tech = await edit('add_technology', code=code, capacity_unit='PJ', activity_unit='PJ')
            await edit('connect_technology', technology=tech, target=power, relation='OAR', value=1)
            if code == 'GAS':
                await edit('connect_technology', technology=tech, target=carbon, relation='EAR', value=1)
        for param, row, value in [('AAD', 0, 4), ('VC', 0, 1), ('VC', 1, 3)]:
            await edit('edit_parameter', parameter=param, scenario='SC_0',
                       cells=[dict(row=row, column=y, value=value) for y in ('2025', '2026')])
        before = await self.call('parameter', parameter='MPEL', scenario='SC_0')
        args = dict(run='REF', scenario='SC_0', emission=carbon, caps=[3, 8, 10, -2], expected_revision=rev)
        await self.error('pareto_sweep', **dict(args, caps=[-1, 8]))
        preview = await self.call('pareto_sweep', **args, preview=True)
        self.assertEqual(preview['planned_solves'], 4)
        result = await self.call('pareto_sweep', **args)
        self.assertEqual(result['revision'], rev)
        self.assertEqual([r.get('emissions') for r in result['items']], [3, 8, 8, None])
        self.assertEqual(result['summary']['failed'], 1)
        self.assertGreater(result['items'][0]['objective'], result['items'][1]['objective'])
        saved = await self.call('experiment', experiment_id=result['id'])
        self.assertEqual(saved['frontier'], [1, 2, 3])
        self.assertEqual(before, await self.call('parameter', parameter='MPEL', scenario='SC_0'))
        await self.error('results', run='REF', variable='OV')
        await edit('solve', run='REF')
        base = await self.call('levelized_cost', run='REF', indicator='LCOE', technologies=['GAS'], commodity=power)
        self.assertAlmostEqual(base['value'], 1, delta=0.01)
