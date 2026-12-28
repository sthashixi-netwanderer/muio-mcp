"""Read-only regression checks against the packaged CLEWs saved pivots."""
import unittest
from types import SimpleNamespace

import analysis_tools
import analytics
from workspace import LOCAL, ROOT, Model


class AnalyticsRegression(unittest.TestCase):
    def setUp(self):
        self.model = Model(ROOT / LOCAL / 'CLEWs Demo')
        tools = {}
        api = SimpleNamespace(workspace=SimpleNamespace(model=lambda: self.model),
                              tool=lambda fn: tools.setdefault(fn.__name__, fn),
                              Offset=int, Limit=int, Result=dict,
                              page=lambda rows, offset, limit: {'items': rows[offset:offset + limit]})
        analytics.register(api)
        analysis_tools.register(api)
        self.query = tools['query_results']
        self.compare = tools['compare_results']
        self.share = tools['renewable_share']
        self.renewables = ['TEC_iqixl', 'PWRSOL', 'PWRHYD']

    def compare_share(self, **kwargs):
        return self.compare('REF', 'RETRG', metrics=['renewable_share'], years=[2020],
                            renewable_technologies=self.renewables, **kwargs)['items']

    def test_share_needs_an_explicit_denominator_or_commodity(self):
        with self.assertRaisesRegex(ValueError, 'commodity|denominator'):
            self.compare_share()

    def test_conflicting_commodity_aliases_cannot_silently_change_the_denominator(self):
        with self.assertRaisesRegex(ValueError, 'Comm|commodity'):
            self.compare_share(filters={'commodity': 'ELC002', 'Comm': 'ELC001'})

    def test_electricity_share_excludes_water_land_and_downstream_production(self):
        row, = self.compare_share(filters={'CommId': 'COM_iv1pn'})
        self.assertAlmostEqual(row['left'], 52.2773 / 185.4438)
        self.assertAlmostEqual(row['right'], 52.2773 / 183.0594)
        self.assertAlmostEqual(row['left_denominator'], 185.4438)
        self.assertAlmostEqual(row['right_numerator'], 52.2773)
        self.assertEqual(row['denominator_unit'], 'PJ')
        self.assertEqual(row['commodity'], 'ELC001')
        self.assertTrue(row['assumptions'])

    def test_explicit_generation_set_matches_standalone_share(self):
        generation = ['PWRCOA', 'PWRGAS', *self.renewables]
        row, = self.compare_share(denominator_technologies=generation)
        standalone, = self.share('RETRG', self.renewables, generation, year=2020)['items']
        self.assertAlmostEqual(standalone['denominator'], 185.2012)
        self.assertAlmostEqual(row['right'], standalone['share'])
        self.assertEqual(row['right_denominator'], standalone['denominator'])

    def test_exclusions_remove_renewable_production_from_both_sides(self):
        row, = self.share('REF', self.renewables, commodity='ELC001', year=2020,
                          exclude_technologies=['PWRHYD'])['items']
        self.assertAlmostEqual(row['numerator'], 11.5031)
        self.assertAlmostEqual(row['denominator'], 144.6696)

    def test_mixed_unit_denominator_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'unit'):
            self.share('REF', self.renewables, [*self.renewables, 'LNDBLT'], year=2020)

    def test_query_and_comparison_refuse_incompatible_group_totals(self):
        for variable, metric in [('TCA', 'installed_capacity'), ('TATABM', 'activity'),
                                 ('PBT_y', 'generation'), ('ATE', 'emissions')]:
            with self.subTest(variable=variable), self.assertRaisesRegex(ValueError, 'unit|emission'):
                self.query('REF', variable, year=2020, group_by=[])
            with self.subTest(metric=metric), self.assertRaisesRegex(ValueError, 'unit|emission'):
                self.compare('REF', 'RETRG', metrics=[metric], years=[2020], group_by=[])

    def test_share_transform_checks_units_across_individually_valid_groups(self):
        with self.assertRaisesRegex(ValueError, 'unit'):
            self.query('REF', 'TCA', year=2020, group_by=['Tech'], transform='share')

    def test_annual_name_fallback_keeps_the_underlying_unit_check(self):
        with self.assertRaisesRegex(ValueError, 'unit'):
            self.query('REF', 'TCA_y', year=2020, group_by=[])

    def test_share_denominator_is_computed_before_top_n(self):
        row, = self.query('REF', 'PBT_y', year=2020, filters={'commodity': 'ELC001'},
                          group_by=['Tech'], transform='share', sort_by='value', top_n=1)['items']
        self.assertAlmostEqual(row['share'], 124.7461 / 185.4438)
        self.assertAlmostEqual(row['denominator'], 185.4438)
        self.assertEqual(row['unit'], 'PJ')

    def test_sparse_selection_is_not_a_year_over_year_change(self):
        rows = self.query('REF', 'TCA', years=[2024, 2034, 2035], filters={'Tech': 'PWRSOL'},
                          transform='yoy')['items']
        self.assertIsNone(rows[1]['yoy_change'])
        self.assertIsNone(rows[1]['yoy_percent'])
        self.assertAlmostEqual(rows[2]['yoy_change'], 3.3878)
        self.assertAlmostEqual(rows[2]['yoy_percent'], 3.3878 / 26.3173 * 100)

    def test_pivot_keeps_requested_column_order(self):
        result = self.query('REF', 'TCA', years=[2035, 2020], filters={'Tech': 'PWRSOL'}, transform='pivot')
        self.assertEqual(result['pivot'], {'columns': ['2035', '2020'], 'index': ['Tech=PWRSOL'],
                                           'values': [[29.7051, 0.0]]})

    def test_timeslice_and_constraint_id_filters(self):
        for variable, filters, dimension, code in [
                ('D', {'TsId': 'TS_0', 'Comm': 'COA'}, 'Ts', 'SD'),
                ('UDCI_d', {'constraint': 'CO_nfp2y'}, 'Con', 'RE_target')]:
            with self.subTest(variable=variable):
                row, = self.query('REF', variable, year=2020, filters=filters)['items']
                self.assertEqual(row['dimensions'][dimension], code)

    def test_objective_is_one_horizon_value_even_with_year_selection(self):
        result = self.query('REF', 'OV', years=[2020, 2035], transform='pivot')
        row, = result['items']
        self.assertEqual(row['column'], 'ObjectiveValue')
        self.assertIsNone(row['year'])
        self.assertAlmostEqual(row['value'], -24729.92171361)
        self.assertEqual(result['pivot']['columns'], ['ObjectiveValue'])

    def test_annual_dimensions_cannot_slice_the_system_objective(self):
        row, = self.query('REF', 'OV', year=2020, filters={'Tech': 'PWRSOL'}, group_by=['Tech'])['items']
        self.assertEqual(row['dimensions'], {})
        self.assertAlmostEqual(row['value'], -24729.92171361)

    def test_mixed_comparison_keeps_objective_and_filters_only_annual_rows(self):
        rows = self.compare('REF', 'RETRG', metrics=['installed_capacity', 'system_cost'],
                            years=[2035], filters={'Tech': 'PWRSOL'})['items']
        self.assertEqual([row['column'] for row in rows], ['2035', 'ObjectiveValue'])
        self.assertEqual(rows[0]['unit'], 'GW')
        self.assertAlmostEqual(rows[1]['delta'], 49.71244404)
        self.assertIn('USD', rows[1]['unit'])
        self.assertTrue(rows[1]['assumptions'])
