import unittest
from contextlib import AsyncExitStack

import test_bridge


class Intelligence(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_bridge.BridgeTest.asyncSetUp
    connect = test_bridge.BridgeTest.connect
    call = test_bridge.BridgeTest.call
    error = test_bridge.BridgeTest.error

    async def test_inspect_search_and_describe(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            rev = (await self.call('open_model', name=test_bridge.DEMO))['revision']
            summary = await self.call('inspect_model', detail='summary')
            self.assertEqual(summary['name'], test_bridge.DEMO)
            self.assertEqual(summary['horizon'], [2020, 2035])
            self.assertEqual(summary['revision'], rev)
            self.assertEqual(summary['counts']['technologies'], 30)
            self.assertGreaterEqual(summary['counts']['commodities'], 20)
            self.assertEqual(summary['counts']['emissions'], 4)
            self.assertEqual(summary['counts']['timeslices'], 4)
            self.assertIn('REF', summary['runs'])
            self.assertIn('SC_0', summary['scenarios'])
            self.assertTrue(summary['validation']['last_status'] in ('unknown', 'valid', 'invalid'))

            found = await self.call('search_parameters', query='discount rate')
            ids = [row['id'] for row in found['items']]
            self.assertIn('DR', ids)
            self.assertIn('DRI', ids)

            capital = await self.call('search_parameters', query='capital cost')
            self.assertEqual(capital['items'][0]['id'], 'CC')

            entities = await self.call('search_entities', query='solar', kinds=['technologies'])
            techs = [row['code'] for row in entities['items']]
            self.assertIn('PWRSOL', techs)

            described = await self.call('describe_parameter', parameter='DiscountRate')
            self.assertEqual(described['id'], 'DR')
            self.assertEqual(described['name'], 'DiscountRate')
            self.assertEqual(described['default'], 0.05)
            self.assertEqual(described['unit'], 'fraction')
            self.assertGreaterEqual(described['populated_cells'], 0)
            self.assertIn('r', described['dimensions'])

            await self.error('describe_parameter', parameter='NoSuchParameterXYZ')

    async def test_effective_values_and_diffs(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            await self.call('open_model', name=test_bridge.DEMO)

            discount = await self.call('effective_parameter', run='RETRG', parameter='DR')
            self.assertEqual(discount['total'], 1)
            self.assertEqual(discount['items'][0]['value'], 0.05)
            self.assertEqual(discount['items'][0]['supplied_by'], 'SC_0')

            tax = await self.call('effective_parameter', run='CO2TAX', parameter='EP', row=3, column='2035')
            self.assertEqual(tax['items'][0]['value'], 0.039)
            self.assertEqual(tax['items'][0]['supplied_by'], 'SC_b9q17')

            explained = await self.call('explain_override', run='CO2TAX', parameter='EP', row=3, column='2035')
            self.assertEqual(explained['effective_value'], 0.039)
            self.assertEqual(explained['supplied_by'], 'SC_b9q17')
            self.assertEqual([row['scenario'] for row in explained['chain']], ['SC_0', 'SC_b9q17'])

            scenario_diff = await self.call('diff_scenarios', left='SC_0', right='SC_b9q17', parameter='EP', row=3, column='2035')
            self.assertEqual(scenario_diff['total'], 1)
            self.assertEqual(scenario_diff['items'][0]['left'], 0)
            self.assertEqual(scenario_diff['items'][0]['right'], 0.039)

            run_diff = await self.call('diff_runs', left='REF', right='CO2TAX', parameter='EP', row=3, column='2035')
            self.assertEqual(run_diff['items'][0]['left'], 0)
            self.assertEqual(run_diff['items'][0]['right'], 0.039)

    async def test_transforms_batch_edit_and_clone(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            rev = (await self.call('create_model', name='Transform', start_year=2025, end_year=2026))['revision']

            async def change(action, **kwargs):
                nonlocal rev
                reply = await self.call(action, expected_revision=rev, **kwargs)
                rev = reply['revision']
                return reply

            power = (await change('add_commodity', code='ELC', unit='PJ'))['id']
            tech = (await change('add_technology', code='SUN', capacity_unit='PJ', activity_unit='PJ'))['id']
            await change('connect_technology', technology=tech, target=power, relation='OAR', value=1)
            await change('edit_parameter', parameter='AAD', scenario='SC_0',
                         cells=[dict(row=0, column=y, value=2) for y in ('2025', '2026')])
            await change('edit_parameter', parameter='VC', scenario='SC_0',
                         cells=[dict(row=0, column=y, value=100) for y in ('2025', '2026')])

            preview = await change('transform_parameter', parameter='VC', scenario='SC_0', operation='multiply', value=0.8,
                                   filters={'Tech': 'SUN', 'year': {'gte': 2026}}, dry_run=True)
            self.assertEqual(preview['affected'], 1)
            self.assertEqual(preview['changes'][0]['after'], 80)
            current = await self.call('parameter', parameter='VC', scenario='SC_0')
            self.assertEqual(current['items'][0]['2026'], 100)

            await change('transform_parameter', parameter='VC', scenario='SC_0', operation='multiply', value=0.8,
                         filters={'Tech': 'SUN', 'year': {'gte': 2026}})
            current = await self.call('parameter', parameter='VC', scenario='SC_0')
            self.assertEqual(current['items'][0]['2026'], 80)

            await change('transform_parameter', parameter='VC', scenario='SC_0', operation='clamp', min_value=0, max_value=50,
                         filters={'year': 2025})
            await change('extend_years', end_year=2027)
            await change('transform_parameter', parameter='VC', scenario='SC_0', operation='compound_growth', value=0.1)
            current = await self.call('parameter', parameter='VC', scenario='SC_0')
            for year, expected in zip(('2025', '2026', '2027'), [50, 88, 96.8]):
                self.assertAlmostEqual(current['items'][0][year], expected)

            scenario = (await change('add_scenario', name='Interp'))['scenario_id']
            await change('edit_parameter', parameter='VC', scenario=scenario,
                         cells=[dict(row=0, column='2025', value=100), dict(row=0, column='2027', value=300)])
            await change('transform_parameter', parameter='VC', scenario=scenario, operation='interpolate')
            override = await self.call('parameter', parameter='VC', scenario=scenario)
            self.assertEqual(override['items'][0]['2026'], 200)
            await change('transform_parameter', parameter='VC', scenario=scenario, operation='copy_from', source_scenario='SC_0')
            override = await self.call('parameter', parameter='VC', scenario=scenario)
            self.assertEqual(override['items'][0]['2025'], 50)
            await change('transform_parameter', parameter='VC', scenario=scenario, operation='clear_override')
            override = await self.call('parameter', parameter='VC', scenario=scenario)
            self.assertIsNone(override['items'][0]['2025'])

            await change('configure_timeslices', slices=[{'code': 'DAY', 'share': 0.5}, {'code': 'NIGHT', 'share': 0.5}])
            await change('edit_parameter', parameter='YS', scenario='SC_0',
                         cells=[dict(row=r, column='2025', value=2) for r in (0, 1)])
            await change('transform_parameter', parameter='YS', scenario='SC_0', operation='normalize', value=1,
                         filters={'year': 2025})
            yearsplit = await self.call('parameter', parameter='YS', scenario='SC_0')
            self.assertEqual([r['2025'] for r in yearsplit['items']], [0.5, 0.5])

            await self.error('batch_edit', expected_revision=rev, edits=[
                dict(parameter='VC', scenario='SC_0', operation='set', value=999),
                dict(parameter='NOPE', scenario='SC_0', operation='set', value=1)])
            current = await self.call('parameter', parameter='VC', scenario='SC_0')
            self.assertNotEqual(current['items'][0]['2025'], 999)

            await change('batch_edit', edits=[
                dict(parameter='VC', scenario='SC_0', operation='set', value=7, filters={'year': 2025}),
                dict(parameter='AAD', scenario='SC_0', operation='add', value=1, filters={'year': 2025})])
            self.assertEqual((await self.call('parameter', parameter='VC', scenario='SC_0'))['items'][0]['2025'], 7)
            self.assertEqual((await self.call('parameter', parameter='AAD', scenario='SC_0'))['items'][0]['2025'], 3)

            configs = await self.call('configuration', section='osy-tech', limit=10)
            cloned = await change('clone_technology', technology=tech, code='SUN2')
            self.assertNotEqual(cloned['id'], tech)
            after_clone = await self.call('configuration', section='osy-tech', limit=10)
            self.assertIn('SUN2', [r['Tech'] for r in after_clone['items']])
            self.assertEqual(len(configs['items']), 1)

    async def test_diagnose_compare_and_workspace_aliases(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            rev = (await self.call('open_model', name=test_bridge.DEMO))['revision']
            compared = await self.call('compare_results', left='REF', right='RETRG',
                                       metrics=['installed_capacity', 'system_cost'], years=[2035],
                                       filters={'Tech': 'PWRSOL'})
            capacity = [r for r in compared['items'] if r['metric'] == 'installed_capacity']
            self.assertEqual(capacity[0]['left'], 29.7051)
            self.assertEqual(capacity[0]['right'], 32.5085)

            await self.call('edit_parameter', parameter='TAMinC', scenario='SC_0', expected_revision=rev,
                            cells=[dict(row=0, column='2020', value=9999999)])
            rev = (await self.call('configuration'))['revision']
            issues = await self.call('diagnose_model', run='REF', level='comprehensive', limit=100)
            self.assertTrue(any(i['code'] == 'bounds' for i in issues['items']))
            classified = await self.call('diagnose_infeasibility', run='REF', limit=100)
            self.assertTrue(any(i['code'] == 'bounds' for i in classified['confirmed']))
            self.assertTrue(classified['solver_limitations'])

            saved = await self.call('create_checkpoint', name='AliasBaseline', expected_revision=rev)
            listed = await self.call('list_checkpoints')
            self.assertIn('AliasBaseline', [r['name'] for r in listed['items']])
            workspace = await self.call('save_workspace', name='DemoWork', expected_revision=rev)
            changed = await self.call('describe_model', description='Trial', expected_revision=rev)
            rev = changed['revision']
            await self.call('resume_workspace', name='DemoWork', expected_revision=rev)
            self.assertNotEqual((await self.call('configuration'))['properties']['osy-desc'], 'Trial')
            rev = (await self.call('configuration'))['revision']
            await self.call('undo', expected_revision=rev)
            rev = (await self.call('configuration'))['revision']
            await self.call('redo', expected_revision=rev)
            self.assertNotEqual((await self.call('configuration'))['properties']['osy-desc'], 'Trial')
            self.assertEqual(workspace['name'], 'DemoWork')
            self.assertTrue(saved['id'])

    async def test_query_results_aggregation_and_transforms(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            await self.call('open_model', name=test_bridge.DEMO)

            top = await self.call('query_results', run='REF', variable='TCA', year=2020,
                                  filters={'Tech': ['PWRTRN', 'PWRCOA', 'PWRGAS']},
                                  group_by=['Tech'], aggregation='sum', sort_by='value', top_n=2)
            self.assertEqual([r['dimensions']['Tech'] for r in top['items']], ['PWRTRN', 'PWRCOA'])
            self.assertAlmostEqual(top['items'][0]['value'], 7.6913)

            shares = await self.call('query_results', run='REF', variable='PBT_y', year=2020,
                                     filters={'Comm': 'ELC001'}, group_by=['Tech'], aggregation='sum',
                                     transform='share')
            solar_coal = next(r for r in shares['items'] if r['dimensions']['Tech'] == 'PWRCOA')
            self.assertAlmostEqual(solar_coal['share'], 124.7461 / 185.4438, places=6)

            cumulative = await self.call('query_results', run='REF', variable='ATE', years=[2020, 2021],
                                         filters={'Emi': 'CO2'}, group_by=['Emi'], aggregation='sum',
                                         transform='cumulative')
            by_year = {r['column']: r for r in cumulative['items']}
            self.assertGreater(by_year['2021']['cumulative'], by_year['2021']['value'])
            self.assertAlmostEqual(by_year['2021']['cumulative'], by_year['2020']['value'] + by_year['2021']['value'])

            growth = await self.call('query_results', run='REF', variable='TCA', years=[2020, 2035],
                                     filters={'Tech': 'PWRSOL'}, group_by=['Tech'], aggregation='sum',
                                     transform='yoy')
            last = [r for r in growth['items'] if r['column'] == '2035'][0]
            self.assertAlmostEqual(last['value'], 29.7051)
            self.assertIn('yoy_change', last)

    async def test_energy_analytics(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            await self.call('open_model', name=test_bridge.DEMO)
            generation = ['TEC_lh54o', 'TEC_zkcws', 'TEC_iqixl', 'TEC_k4udp', 'TEC_rlg98']

            mix = await self.call('capacity_mix', run='REF', year=2020, technologies=generation)
            coal = next(r for r in mix['items'] if r['technology'] == 'PWRCOA')
            self.assertAlmostEqual(coal['share'], 0.5, places=5)

            gen = await self.call('generation_mix', run='REF', year=2020, commodity='ELC001', technologies=generation)
            coal_gen = next(r for r in gen['items'] if r['technology'] == 'PWRCOA')
            self.assertAlmostEqual(coal_gen['share'], 124.7461 / 185.4438, places=6)

            share = await self.call('renewable_share', run='REF', year=2020,
                                    renewable_technologies=generation[2:], denominator_technologies=generation)
            self.assertEqual(share['items'][0]['unit'], 'PJ')
            self.assertAlmostEqual(share['items'][0]['share'], 0.2819, delta=0.001)

            intensity = await self.call('emission_intensity', run='REF', year=2020, emission='CO2EQ',
                                        denominator='production', denominator_technologies=generation)
            self.assertAlmostEqual(intensity['items'][0]['intensity'], 186.0, delta=0.5)

            balance = await self.call('energy_balance', run='REF', year=2020, commodity='ELC002')
            row = balance['items'][0]
            self.assertAlmostEqual(row['production'], 166.8994, places=4)
            self.assertAlmostEqual(row['slack'], 0, delta=0.01)

            costs = await self.call('technology_cost', run='REF', year=2020, technologies=['TEC_0'])
            self.assertAlmostEqual(costs['items'][0]['total'], 568.8591, delta=0.01)
            self.assertEqual(costs['currency'], 'USD')

            duals = await self.call('marginal_analysis', run='REF', variable='EBTs_d', commodity='COA', year=2020)
            self.assertTrue(any(abs(r['value']) >= 1.5 for r in duals['items']))

            abatement = await self.call('abatement_cost', policy_run='CO2TAX', reference_run='REF', emission='CO2EQ')
            self.assertAlmostEqual(abatement['abatement_cost'], 253.7, delta=0.5)

            dependency = await self.call('energy_dependency', run='REF', year=2020, commodity='DSL',
                                         import_technologies=['TEC_tam1a'])
            self.assertAlmostEqual(dependency['items'][0]['share'], 1.0)

            stranded = await self.call('stranded_capacity', run='REF', year=2020)
            idle = next(r for r in stranded['items'] if r['technology'] == 'DEMAGRGWTWAT')
            self.assertAlmostEqual(idle['idle_capacity'], 0.5)

            utilization = await self.call('technology_utilization', run='REF', year=2020, technologies=['TEC_lh54o'])
            self.assertAlmostEqual(utilization['items'][0]['utilization'], 0.791, delta=0.002)

    async def test_background_jobs_and_manifest(self):
        import asyncio
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            rev = (await self.call('open_model', name=test_bridge.DEMO))['revision']
            submitted = await self.call('submit_solve', runs=['REF'], expected_revision=rev, solver='cbc', wait=False)
            self.assertTrue(submitted['job_id'])
            self.assertIn(submitted['status'], ('queued', 'running', 'completed'))
            status = submitted
            for _ in range(100):
                status = await self.call('job_status', job_id=submitted['job_id'])
                if status['status'] in ('completed', 'failed', 'cancelled', 'interrupted'):
                    break
                await asyncio.sleep(0.2)
            self.assertEqual(status['status'], 'completed', status)
            self.assertAlmostEqual(status['results'][0]['objective'], -24729.92171361, places=5)
            self.assertIn('manifest', status['results'][0])

            listed = await self.call('list_jobs')
            self.assertIn(submitted['job_id'], [job['job_id'] for job in listed['items']])
            logs = await self.call('job_logs', job_id=submitted['job_id'])
            self.assertIn('REF', logs['text'])

            manifest = await self.call('run_manifest', run='REF')
            self.assertEqual(manifest['run'], 'REF')
            self.assertEqual(manifest['solver'], 'cbc')
            for key in ('model_sha256', 'effective_inputs_sha256', 'formulation_sha256', 'data_sha256', 'results_sha256'):
                self.assertTrue(manifest['fingerprints'][key], key)
            self.assertEqual(manifest['scenario_order'], ['SC_0'])

            await self.error('job_status', job_id='0' * 24)

    async def test_experiment_preview_and_structured_errors(self):
        import json
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            rev = (await self.call('open_model', name=test_bridge.DEMO))['revision']
            preview = await self.call('sensitivity_analysis', run='REF', expected_revision=rev, preview=True,
                                      target=dict(parameter='VC', scenario='SC_0', row=0, column='2020'), values=[1, 2, 3])
            self.assertTrue(preview['preview'])
            self.assertEqual(preview['planned_solves'], 3)
            self.assertEqual(preview['revision'], rev)

            text = await self.error('describe_parameter', parameter='DiscountRte')
            payload = json.loads(text[text.index('{'):])
            self.assertEqual(payload['error']['code'], 'UNKNOWN_PARAMETER')
            self.assertIn('DR', payload['error']['suggestions'])
            self.assertEqual(payload['error']['recommended_tool'], 'search_parameters')

            text = await self.error('edit_parameter', parameter='VC', scenario='SC_0', expected_revision='stale',
                                    cells=[dict(row=0, column='2020', value=1)])
            payload = json.loads(text[text.index('{'):])
            self.assertEqual(payload['error']['code'], 'STALE_REVISION')
            self.assertIn('stale', payload['error']['message'])

    async def test_expanded_reports_resources_and_prompts(self):
        import json
        from pathlib import Path
        from pydantic import AnyUrl
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            await self.call('open_model', name=test_bridge.DEMO)
            report = await self.call('export_report', runs=['REF', 'RETRG'], variable='TCA', year=2035,
                                     filters={'Tech': 'PWRSOL'},
                                     formats=['xlsx', 'docx', 'pdf', 'csv', 'md', 'json', 'html'])
            files = {Path(p).suffix: Path(p) for p in report['files']}
            for suffix in ('.xlsx', '.docx', '.pdf', '.csv', '.md', '.json', '.html'):
                self.assertIn(suffix, files)
            self.assertIn('29.7051', files['.csv'].read_text())
            self.assertIn('32.5085', files['.md'].read_text())
            payload = json.loads(files['.json'].read_text())
            self.assertEqual(payload['variable'], 'TCA')
            self.assertIn('<html', files['.html'].read_text().lower())
            self.assertIn('Scenario comparison', files['.md'].read_text())

            resources = await self.client.list_resources()
            uris = {str(resource.uri) for resource in resources.resources}
            self.assertIn('muio://model/summary', uris)
            self.assertIn('muio://workspace/history', uris)
            templates = await self.client.list_resource_templates()
            template_uris = {template.uriTemplate for template in templates.resourceTemplates}
            self.assertIn('muio://parameters/{parameter}', template_uris)
            self.assertIn('muio://runs/{run}/results', template_uris)

            summary = await self.client.read_resource(AnyUrl('muio://model/summary'))
            self.assertIn(test_bridge.DEMO, summary.contents[0].text)
            parameter = await self.client.read_resource(AnyUrl('muio://parameters/DR'))
            self.assertEqual(json.loads(parameter.contents[0].text)['id'], 'DR')
            results = await self.client.read_resource(AnyUrl('muio://runs/REF/results'))
            self.assertIn('-24729', results.contents[0].text)

            prompts = await self.client.list_prompts()
            names = {prompt.name for prompt in prompts.prompts}
            for expected in ('explain_model', 'audit_model', 'compare_scenarios', 'investigate_infeasibility',
                             'perform_sensitivity_analysis', 'prepare_research_report', 'evaluate_renewable_target'):
                self.assertIn(expected, names)
            prompt = await self.client.get_prompt('explain_model', {})
            text = ' '.join(message.content.text for message in prompt.messages if hasattr(message.content, 'text'))
            self.assertIn('inspect_model', text)
