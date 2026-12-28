"""Synthetic source responses and locally staged observations only."""
import json
import subprocess
import sys
import unittest
from contextlib import AsyncExitStack
from types import SimpleNamespace
from unittest.mock import patch

import sources
import test_bridge


def eurostat():
    # A sparse, out-of-order JSON-stat cube with singleton non-time dimensions.
    indexes = {'freq': {'A': 0}, 'nrg_bal': {'REN_ELC': 0}, 'unit': {'PC': 0},
               'geo': {'EL': 0}, 'time': {'2022': 2, '2020': 0, '2021': 1}}
    return {'class': 'dataset', 'version': '2.0', 'id': list(indexes), 'size': [1, 1, 1, 1, 3],
            'dimension': {k: {'category': {'index': v}} for k, v in indexes.items()},
            'value': {'0': 0, '2': 45.5}, 'status': {'2': 'p'}, 'updated': '2025-01-01T00:00:00Z',
            'extension': {'id': 'NRG_IND_REN'}}


class Providers(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('sources.httpx.stream', side_effect=AssertionError('Unexpected HTTP request')))

    def test_owid_uses_direct_annual_mix_urls(self):
        for series, metric, source in [('electricity_demand','demand','total'), ('electricity_generation','generation','total'),
                                       ('solar_generation','generation','solar'), ('wind_generation','generation','wind')]:
            request = sources.plan(series, 'GHA', 2020, 2022)
            self.assertEqual(request['url'], 'https://ourworldindata.org/grapher/electricity-mix.csv?frequency=annual'
                             f'&metric={metric}&source={source}&country=GHA&time=2020..2022')

    def test_imf_request_and_annual_series(self):
        query = sources.plan('imf_gdp_current_usd', 'GHA', 2020, 2022)
        self.assertEqual(query['url'], 'https://www.imf.org/external/datamapper/api/v2/NGDPD/GHA?periods=2020,2021,2022')
        raw = {'values': {'NGDPD': {'GHA': {'2019': 9, '2020': 2.5, '2021': None, '2022': 3}}}}
        staged = sources.parse_dataset(query, sources.decode_response(query['url'], json.dumps(raw).encode()))
        self.assertEqual(staged['observations'], {'2020': 2.5, '2022': 3})
        self.assertEqual(sources.factor(staged['unit'], 'USD'), 1e9)
        self.assertIn('IMF', staged['publisher'])
        self.assertIn('NGDPD', staged['citation'])
        self.assertIn('projection', staged['uncertainty'].lower())
        self.assertEqual(staged['url'], query['url'])

    def test_imf_rejects_wrong_series_wrong_country_empty_and_invalid_points(self):
        query = sources.plan('imf_real_gdp_growth', 'GHA', 2020, 2022)
        valid = {'GHA': {'2020': -2.1}}
        self.assertEqual(sources.parse_dataset(query, {'values': {'NGDP_RPCH': valid}})['observations'], valid['GHA'])
        for values in ({'OTHER': valid}, {'NGDP_RPCH': {'KEN': {'2020': 4}}}, {},
                       *({'NGDP_RPCH': {'GHA': item}} for item in [None, {}, {'2020': None}, {'2020Q1': 1},
                                                                   {'2020': True}, {'2020': '2'}, {'2020': float('inf')}])):
            with self.subTest(values=values), self.assertRaises(ValueError):
                sources.parse_dataset(query, {'values': values})

    def test_eurostat_geography_sparse_years_and_flags(self):
        query = sources.plan('eurostat_renewable_electricity_share', 'GRC', 2020, 2022)
        self.assertEqual(query['url'], 'https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/nrg_ind_ren'
                         '?format=JSON&lang=EN&freq=A&unit=PC&nrg_bal=REN_ELC&geo=EL&sinceTimePeriod=2020&untilTimePeriod=2022')
        raw = sources.decode_response(query['url'], json.dumps(eurostat()).encode())
        for vector in [raw['value'], [0, None, 45.5]]:
            staged = sources.parse_dataset(query, dict(raw, value=vector))
            self.assertEqual(staged['observations'], {'2020': 0, '2022': 45.5})
            self.assertEqual(staged['observation_status'], {'2022': 'p'})
            self.assertEqual(staged['publication_updated'], raw['updated'])
            self.assertEqual(staged['country'], 'GRC')
            self.assertEqual(staged['unit'], '%')
            self.assertIn('Eurostat', staged['citation'])
            self.assertEqual(sources.quality(staged)['missing_years'], [2021])

    def test_eurostat_rejects_ambiguous_or_malformed_cubes(self):
        query = sources.plan('eurostat_renewable_electricity_share', 'GRC', 2020, 2022)
        for dim, index in [('geo', {'DE': 0}), ('freq', {'Q': 0}), ('unit', {'GWH': 0}),
                           ('nrg_bal', {'REN': 0}), ('geo', {'EL': 0, 'DE': 1}),
                           ('time', {'2020': 0, '2021': 0, '2022': 2})]:
            raw = eurostat()
            raw['dimension'][dim]['category']['index'] = index
            with self.subTest(dim=dim), self.assertRaises(ValueError):
                sources.parse_dataset(query, raw)
        for change in [dict(size=[1, 1, 1, 1, 2]), dict(value={'0': 1, '3': 2}), dict(value=[1]),
                       dict(extension={'id': 'OTHER'}), dict(value={'0': float('nan')})]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                sources.parse_dataset(query, dict(eurostat(), **change))

    def test_offline_request_restrictions(self):
        for args in [('eurostat_renewable_energy_share', 'GHA', 2020, 2021),
                     ('population', 'ALL', 2020, 2021), ('population', 'WLD', 2020, 2021),
                     ('imf_real_gdp_growth', 'ZZZ', 2020, 2021),
                     ('imf_gdp_current_usd', 'GHA&x=2', 2020, 2021),
                     ('imf_gdp_current_usd', 'GHA', 2021, 2020), ('https://example.org', 'GHA', 2020, 2021)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                sources.plan(*args)

    def test_new_providers_fail_closed_when_desktop_unavailable(self):
        for series in ['imf_real_gdp_growth', 'eurostat_renewable_energy_share']:
            query = sources.plan(series, 'DEU', 2020, 2022)
            with patch('sources.subprocess.run', side_effect=FileNotFoundError()), self.assertRaisesRegex(ValueError, 'No request sent'):
                sources.retrieve(query)

    def test_expired_and_failed_requests_cannot_be_replayed(self):
        tools = registered_tools()
        args = 'imf_real_gdp_growth', 'GHA', 2020, 2021
        with patch('sources.time.monotonic', side_effect=[0, 601]):
            key = tools['preview_source'](*args)['request_id']
            with self.assertRaisesRegex(ValueError, 'expired'):
                tools['retrieve_data'](key)
        with self.assertRaisesRegex(ValueError, 'stale'):
            tools['retrieve_data'](key)
        key = tools['preview_source'](*args)['request_id']
        with patch('sources.subprocess.run', side_effect=FileNotFoundError()), self.assertRaisesRegex(ValueError, 'No request sent'):
            tools['retrieve_data'](key)
        with self.assertRaisesRegex(ValueError, 'stale'):
            tools['retrieve_data'](key)

    def test_verify_command_defaults_to_offline_preview(self):
        process = subprocess.run([sys.executable, '-B', 'bridge/verify_sources.py', 'imf_real_gdp_growth'],
                                 cwd=test_bridge.ROOT, stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True, timeout=45)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertIn('https://www.imf.org/external/datamapper/api/v2/NGDP_RPCH/DEU?', process.stdout)
        self.assertIn('Preview only', process.stdout)

    def test_duplicate_years_do_not_silently_replace_earlier_measurements(self):
        plan = sources.plan('electricity_demand', 'GHA', 2020, 2021)
        with self.assertRaises(ValueError):
            sources.parse_dataset(plan, 'Entity,Code,Year,Demand\nGhana,GHA,2020,1\nGhana,GHA,2020,2\n')
        with self.assertRaises(ValueError):
            sources.decode_response('https://www.imf.org/external/datamapper/api/v2/NGDPD/GHA',
                                    b'{"values":{"NGDPD":{"GHA":{"2020":5,"2020":6}}}}')

    def test_read_only_tools_on_staged_annual_data(self):
        ws = SimpleNamespace(pending={}, model=lambda: None)
        tools = registered_tools(ws)

        def stage(unit, values):
            return tools['stage_values']('A', 'Survey', unit, values, 'Estimated')['id']

        left = stage('GWh', {'2020': 0, '2022': 100})
        right = stage('MWh', {'2020': 500, '2021': 1000, '2022': 110000})
        check = tools['dataset_quality'](left)
        self.assertEqual(check['dataset_id'], left)
        self.assertEqual(check['missing_years'], [2021])
        self.assertEqual(check['zero_years'], [2020])
        self.assertEqual(check['uncertainty'], 'Estimated')
        self.assertEqual(tools['dataset_quality'](left, start=2019, end=2023)['missing_years'], [2019, 2021, 2023])
        comparison = tools['compare_datasets'](left, right)
        self.assertEqual(comparison['unit'], 'GWh')
        self.assertEqual(comparison['overlap'], 2)
        a, b, c = comparison['items']
        self.assertIsNone(a['percent_change'])
        self.assertAlmostEqual(a['difference'], .5)
        self.assertIsNone(b['left'])
        self.assertIsNone(b['difference'])
        self.assertEqual(c['year'], 2022)
        self.assertAlmostEqual(c['difference'], 10)
        self.assertAlmostEqual(c['percent_change'], 10)
        converted = tools['compare_datasets'](left, right, target_unit='MWh', offset=2, limit=1)
        self.assertEqual(converted['overlap'], 2)
        self.assertAlmostEqual(converted['items'][0]['difference'], 10000)
        self.assertEqual(tools['dataset_quality'](left, start=2023, end=2024)['coverage_fraction'], 0)
        with self.assertRaises(ValueError):
            tools['dataset_quality'](left, start=2024, end=2020)
        with self.assertRaisesRegex(ValueError, 'Incompatible'):
            tools['compare_datasets'](left, stage('MW', {'2020': 2}))
        ws.pending.clear()
        with self.assertRaisesRegex(ValueError, 'stale'):
            tools['dataset_quality'](left)


def registered_tools(ws=None):
    tools = {}
    sources.register(SimpleNamespace(tool=lambda f: tools.update({f.__name__: f}),
                                     workspace=ws or SimpleNamespace(pending={}, model=lambda: None),
                                     page=lambda rows, offset, limit: {'items': rows[offset:offset + limit]},
                                     Result=dict, Description=str, Offset=int, Limit=int))
    return tools


class SourceDiscovery(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_bridge.BridgeTest.asyncSetUp
    connect = test_bridge.BridgeTest.connect
    call = test_bridge.BridgeTest.call

    async def test_offline_catalog_and_tools_with_disposable_model(self):
        async with AsyncExitStack() as stack:
            await self.connect(stack)
            info = await self.call('data_sources')
            self.assertIn('imf_real_gdp_growth', info['www.imf.org'])
            self.assertIn('eurostat_renewable_energy_share', info['ec.europa.eu'])
            page = await self.call('search_data_sources', query='Eurostat ReNewAble', limit=1)
            self.assertGreaterEqual(page['total'], 2)
            self.assertEqual(page['next_offset'], 1)
            self.assertTrue(page['items'][0]['documentation'].startswith('https://ec.europa.eu/'))
            self.assertEqual((await self.call('search_data_sources', query='NGDP_RPCH'))['items'][0]['series'],
                             'imf_real_gdp_growth')
            revision = (await self.call('open_model', name=test_bridge.DEMO))['revision']
            preview = await self.call('preview_source', series='imf_real_gdp_growth', country='DEU', start=2020, end=2021)
            self.assertTrue(preview['consent_required'])
            args = dict(publisher='Local', citation='Sample', unit='GWh', uncertainty='Unknown')
            left = await self.call('stage_values', **args, observations={'2020': 1, '2022': 0})
            right = await self.call('stage_values', **args, observations={'2020': 2})
            self.assertEqual((await self.call('dataset_quality', dataset_id=left['id']))['missing_years'], [2021])
            result = await self.call('compare_datasets', left=left['id'], right=right['id'])
            self.assertEqual(result['revision'], revision)
            self.assertEqual(result['items'][0]['difference'], 1)
            self.assertEqual(test_bridge.digest(self.store / test_bridge.DEMO), self.original)
