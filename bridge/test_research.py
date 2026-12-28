import unittest
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import test_bridge


class Research(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_bridge.BridgeTest.asyncSetUp
    connect = test_bridge.BridgeTest.connect
    call = test_bridge.BridgeTest.call
    error = test_bridge.BridgeTest.error

    async def test_comparison_and_checks(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            rev = (await self.call('open_model', name=test_bridge.DEMO))['revision']
            args = dict(left='REF', right='RETRG', variable='TCA', year=2035)
            result = await self.call('compare_results', **args, filters={'Tech': 'PWRSOL'})
            self.assertEqual(result['total'], 1)
            self.assertAlmostEqual(result['items'][0]['delta'], 2.8034)
            await self.error('compare_results', **args, filters={'unknown': 'a'})
            await self.call('edit_parameter', parameter='TAMinC', scenario='SC_0', expected_revision=rev,
                            cells=[dict(row=0, column='2020', value=9999999)])
            issues = await self.call('diagnose', run='REF', limit=100)
            self.assertTrue(any(i['code'] == 'bounds' for i in issues['items']))

    async def test_history(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            rev = (await self.call('open_model', name=test_bridge.DEMO))['revision']
            saved = await self.call('checkpoint', name='Baseline', expected_revision=rev)
            changed = await self.call('describe_model', description='Trial', expected_revision=rev)
            diff = await self.call('compare_checkpoint', checkpoint_id=saved['id'])
            self.assertIn('Trial', str(diff['items']))
            await self.error('undo', expected_revision=rev)
            await self.call('undo', expected_revision=changed['revision'])
            self.assertNotEqual((await self.call('configuration'))['properties']['osy-desc'], 'Trial')
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            self.assertEqual((await self.call('history'))['items'][0]['name'], 'Baseline')
            await self.call('restore_checkpoint', checkpoint_id=saved['id'])
            self.assertEqual((await self.call('list_runs'))['items'][0]['run'], 'REF')

    async def test_reports(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            await self.call('open_model', name=test_bridge.DEMO)
            flow = await self.call('energy_network')
            self.assertIn('MINCOA', flow['mermaid'])
            report = await self.call('export_report', runs=['REF', 'RETRG'], variable='TCA',
                                     year=2035, filters={'Tech': 'PWRSOL'})
            files = {Path(p).suffix: Path(p) for p in report['files']}
            with ZipFile(files['.xlsx']) as book:
                self.assertTrue(any('charts/chart' in n for n in book.namelist()))
                self.assertIn(b'29.7051', book.read('xl/worksheets/sheet1.xml'))
            with ZipFile(files['.docx']) as doc:
                self.assertIn(b'32.5085', doc.read('word/document.xml'))
            self.assertTrue(files['.pdf'].read_bytes().startswith(b'%PDF'))

    async def test_author_and_experiment(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            rev = (await self.call('create_model', name='Tiny', start_year=2025, end_year=2026))['revision']

            async def change(action, **kwargs):
                nonlocal rev
                reply = await self.call(action, expected_revision=rev, **kwargs)
                rev = reply['revision']
                return reply.get('id')

            comm = await change('add_commodity', code='ELC', unit='PJ')
            tech = await change('add_technology', code='SUN', capacity_unit='GW', activity_unit='PJ')
            await change('connect_technology', technology=tech, target=comm, relation='OAR', value=1)
            await change('edit_parameter', parameter='AAD', scenario='SC_0', cells=[dict(row=0, column='2025', value=2)])
            await change('extend_years', end_year=2027)
            grid = await self.call('parameter', parameter='AAD', scenario='SC_0')
            self.assertEqual(grid['items'][0]['2025'], 2)
            self.assertIn('2027', grid['items'][0])
            await change('configure_timeslices', slices=[{'code':'DAY','share':0.6},{'code':'NIGHT','share':0.4}])
            self.assertEqual((await self.call('parameter', parameter='YS', scenario='SC_0'))['items'][1]['2025'], 0.4)
            await self.error('add_technology', code='SUN', capacity_unit='GW', activity_unit='PJ', expected_revision=rev)
            await change('set_run', run='SECOND', active=['SC_0'])
            await change('batch_solve', runs=['REF', 'SECOND'])
            target = dict(parameter='VC', scenario='SC_0', row=0, column='2025')
            args = dict(run='REF', expected_revision=rev)
            await self.error('monte_carlo', **args, samples=2, seed=123, inputs=[
                dict(target=dict(target, through_year=2027), low=1, high=4),
                dict(target=dict(target, column='2026'), low=1, high=3)])
            sweep = await self.call('sensitivity_analysis', **args, target=target, values=[4, 1])
            self.assertLess(sweep['items'][0]['objective'], sweep['items'][1]['objective'])
            self.assertEqual(sweep['items'][0]['values'], [1])
            self.assertEqual((await self.call('parameter', parameter='VC', scenario='SC_0'))['items'][0]['2025'], 0.0001)
            mc = await self.call('monte_carlo', **args, inputs=[dict(target=target, low=1, high=4)], samples=3, seed=123)
            self.assertEqual(mc['summary']['count'], 3)
            self.assertAlmostEqual(mc['items'][0]['values'][0], 1.15709079655)
            self.assertEqual((await self.call('experiment', experiment_id=mc['id']))['seed'], 123)
            goal = sum(v['objective'] for v in sweep['items']) / 2
            policy = await self.call('find_break_even', **args, target=target, low=1, high=4, goal=goal, tolerance=0.05)
            self.assertAlmostEqual(policy['estimate'], 2.5, delta=0.05)
            missed = await self.call('find_break_even', **args, target=target, low=1, high=4, goal=-100, tolerance=0.01)
            self.assertEqual(missed['status'], 'unbracketed')
            self.assertIsNone(missed['estimate'])
            emission = await change('add_emission', code='CO2', unit='kt')
            await change('connect_technology', technology=tech, target=emission, relation='EAR', value=0.1)
            await change('add_constraint', code='CAP', technologies=[tech])
            store = await change('add_technology', code='CHARGE', capacity_unit='GW', activity_unit='PJ')
            await change('add_storage', code='BAT', unit='PJ', charge=store, discharge=tech)
            await change('generate', run='REF')
            self.assertIn('BAT', (await self.call('read_text', artifact='data', run='REF'))['text'])

    async def test_policy_sweeps_change_dispatch_without_editing_the_model(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            rev = (await self.call('create_model', name='Policy', start_year=2025, end_year=2026))['revision']

            async def edit(action, **kwargs):
                nonlocal rev
                reply = await self.call(action, expected_revision=rev, **kwargs)
                rev = reply['revision']
                return reply.get('id')

            power = await edit('add_commodity', code='ELC', unit='PJ')
            carbon = await edit('add_emission', code='CO2', unit='kt')
            gas, solar = [await edit('add_technology', code=code, capacity_unit='PJ', activity_unit='PJ')
                          for code in ('GAS', 'SUN')]
            for tech in (gas, solar):
                await edit('connect_technology', technology=tech, target=power, relation='OAR', value=1)
            await edit('connect_technology', technology=gas, target=carbon, relation='EAR', value=1)
            group = await edit('add_constraint', code='RE', technologies=[gas, solar])
            for param, row, value in [('AAD', 0, 4), ('VC', 0, 1), ('VC', 1, 3)]:
                await edit('edit_parameter', parameter=param, scenario='SC_0',
                           cells=[dict(row=row, column=y, value=value) for y in ('2025', '2026')])
            metric = dict(variable='PBT_y', year=2026, filters={'Tech':'SUN'}, aggregate='sum')
            args = dict(run='REF', expected_revision=rev)
            period = dict(scenario='SC_0', column='2025', through_year=2026)
            target = dict(**period, constraint_id=group, renewable_technologies=[solar])
            sweep = await self.call('sensitivity_analysis', **args, target=target, values=[0.25, 0.75], metric=metric)
            self.assertEqual([r['metric'] for r in sweep['items']], [1, 3])
            saved = await self.call('experiment', experiment_id=sweep['id'])
            self.assertCountEqual(saved['constraint_members'][group], [gas, solar])
            self.assertEqual(sweep['revision'], rev)
            search = await self.call('find_break_even', **args, target=target, low=0.25, high=0.75,
                                     goal=2, tolerance=0.01, metric=metric)
            self.assertAlmostEqual(search['estimate'], 0.5)
            original = await self.call('parameter', parameter='CAM', scenario='SC_0')
            self.assertEqual([r['2026'] for r in original['items']], [0, 0])
            await self.error('sensitivity_analysis', **args, target=target, values=[1.2])
            await self.error('sensitivity_analysis', **args, target=dict(target, renewable_technologies=[power]), values=[0.5])
            tax = dict(**period, parameter='EP', row=0)
            taxed = await self.call('sensitivity_analysis', **args, target=tax, values=[3], metric=metric)
            self.assertEqual(taxed['items'][0]['metric'], 4)

    async def test_source_preview_and_staging(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            rev = (await self.call('open_model', name=test_bridge.DEMO))['revision']
            preview = await self.call('preview_source', series='electricity_kwh_per_capita', country='GHA', start=2020, end=2021)
            self.assertIn('https://api.worldbank.org/', preview['url'])
            self.assertIn('GHA', preview['url'])
            await self.error('retrieve_data', request_id='not-a-request')
            staged = await self.call('stage_values', publisher='Survey', citation='Energy survey 2025', unit='GWh',
                                     observations={'2020': 100}, uncertainty='5%')
            args = dict(dataset_id=staged['id'], parameter='SAD', row=0, scenario='SC_0', target_unit='PJ')
            proposed = await self.call('preview_import', **args)
            self.assertAlmostEqual(proposed['changes'][0]['value'], 0.36)
            await self.error('preview_import', **dict(args, parameter='CF'))
            await self.error('preview_import', **dict(args, target_unit='MW'))
            await self.call('apply_import', import_id=proposed['id'], expected_revision=rev)
            await self.error('retrieve_data', request_id=preview['request_id'])
            self.assertIn('Energy survey 2025', str(await self.call('provenance')))
            self.assertAlmostEqual((await self.call('parameter', parameter='SAD', scenario='SC_0'))['items'][0]['2020'], 0.36)


class Consent(unittest.TestCase):
    def test_local_redirect_and_filtering(self):
        import httpx
        import sources
        from contextlib import contextmanager
        from unittest.mock import Mock
        transport = Mock(return_value=httpx.Response(302, headers={'location':'https://example.org/'}))

        @contextmanager
        def offline(method, url, **options):
            with httpx.Client(transport=httpx.MockTransport(transport), **options) as client:
                with client.stream(method, url) as response:
                    yield response

        plan = sources.plan('electricity_demand', 'GHA', 2020, 2021)
        with patch('sources.httpx.stream', offline), self.assertRaises(httpx.HTTPStatusError):
            sources.download(plan['url'])
        self.assertEqual(transport.call_count, 1)
        with patch('sources.subprocess.run') as dialog, patch('sources.download') as fetch:
            dialog.return_value.returncode = 0
            fetch.return_value = 'Entity,Code,Year,Demand\nGhana,GHA,2020,45\nGhana,GHA,2018,8\nKenya,KEN,2020,1\n'
            self.assertEqual(sources.retrieve(plan)['observations'], {'2020':45})

    def test_consent_before_network(self):
        import sources
        plan = sources.plan('electricity_kwh_per_capita', 'GHA', 2020, 2021)
        for result in (1, 5, FileNotFoundError()):
            with patch('sources.subprocess.run') as dialog, patch('sources.download') as fetch:
                if isinstance(result, Exception):
                    dialog.side_effect = result
                else:
                    dialog.return_value.returncode = result
                with self.assertRaises(ValueError):
                    sources.retrieve(plan)
                fetch.assert_not_called()
                self.assertIn(plan['url'], str(dialog.call_args))
                self.assertIn('World Bank', str(dialog.call_args))
        with patch('sources.subprocess.run') as dialog, patch('sources.download') as fetch:
            dialog.return_value.returncode = 0
            fetch.return_value = [{'pages': 1}, [{'date':'2020','value':87,'countryiso3code':'GHA',
                                                   'indicator':{'id':'EG.USE.ELEC.KH.PC'}}]]
            data = sources.retrieve(plan)
            fetch.assert_called_once_with(plan['url'])
            self.assertEqual(data['observations'], {'2020':87})
