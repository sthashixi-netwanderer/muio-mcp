"""Export real demo pivots in isolated profiles, without desktop registration."""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

import figures
from history import record
from workspace import LOCAL, ROOT, Workspace, read, write


class Figures(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict('os.environ', XDG_DATA_HOME=str(self.home)):
            self.ws = Workspace()
        self.case = self.home / 'snapshot'
        shutil.copytree(ROOT / LOCAL / 'CLEWs Demo', self.case, ignore=shutil.ignore_patterns('res'))
        self.ws.adopt(self.case)
        self.mcp = FastMCP('Figure tests')
        figures.register(SimpleNamespace(workspace=self.ws, Result=dict[str, object],
                                         tool=self.mcp.tool(structured_output=True)))

    async def export(self, tool='export_dashboard', **kwargs):
        _, output = await self.mcp.call_tool(tool, kwargs)
        file = Path(output['files'][0])
        self.assertEqual(file.suffix, '.html')
        self.assertTrue(file.resolve().is_relative_to(self.ws.exchange / 'figures'))
        self.assertEqual(output['uri'], file.as_uri())
        text = file.read_text(encoding='utf-8')
        self.assertNotRegex(text, r'<(?:script|link|img)\b[^>]*(?:src|href)=')
        data = json.loads(re.search(r'<script type="application/json" id="data">(.*?)</script>', text, re.S)[1])
        self.assertEqual(data['revision'], self.ws.revision)
        return data, text, output

    async def test_annual_flows_and_comparisons(self):
        data, _, result = await self.export(runs=['REF', 'RETRG'], years=[2035], commodity='COM_iv1pn', emission='CO2')
        self.assertEqual(data['years'], [2035])
        self.assertEqual([run['name'] for run in data['runs']], ['REF', 'RETRG'])
        a, b = [run['annual']['2035'] for run in data['runs']]
        self.assertEqual(list(a['flows']), ['ELC001'])
        flow = a['flows']['ELC001']
        self.assertEqual(flow['unit'], 'PJ')
        self.assertEqual(flow['production']['PWRWND'], 184.0491)
        self.assertEqual(flow['use'], {'PWRTRN': 347.579})
        self.assertAlmostEqual(flow['residual'], -0.0001)
        self.assertEqual(flow['status'], 'balanced')
        self.assertEqual(a['capacity']['GW']['PWRSOL'], 29.7051)
        self.assertEqual(b['capacity']['GW']['PWRSOL'], 32.5085)
        self.assertNotIn('MINCOA', a['capacity']['GW'])
        self.assertEqual(a['capacity']['PJ']['MINCOA'], 473.04)
        self.assertEqual(list(a['emissions']), ['CO2'])
        self.assertAlmostEqual(a['emissions']['CO2']['value'], 45459.0016)
        self.assertAlmostEqual(b['emissions']['CO2']['value'], 41417.3032)
        self.assertEqual(a['emissions']['CO2']['unit'], 'kTon')
        self.assertEqual(result['balance_counts'], {'balanced': 2})

    async def test_demand_and_capacity_are_included_without_mixing_commodities(self):
        data, _, _ = await self.export(runs=['REF'], years=[2035, 2034])
        annual = data['runs'][0]['annual']
        self.assertEqual(set(annual), {'2034', '2035'})
        flows = annual['2035']['flows']
        self.assertEqual(flows['ELC002']['accumulated'], 477)
        self.assertAlmostEqual(flows['ELC002']['residual'], 0)
        self.assertAlmostEqual(flows['DSL']['new_capacity']['PWRSOL'], 0.3388)
        self.assertAlmostEqual(flows['DSL']['residual'], 0)
        self.assertAlmostEqual(flows['LWAT']['total_capacity']['PWRHYD'], 0.021)
        self.assertNotEqual(flows['LWAT']['unit'], 'PJ')

    async def test_unbalanced_and_incomplete_are_not_reported_as_balanced(self):
        path = self.case / 'view/RYCTs.json'
        table = read(path)
        next(r for r in table['D']['REF'] if r['Comm'] == 'ELC001')['2035'] = 7
        write(path, table)
        args = dict(runs=['REF'], year=2035, commodity='ELC001')
        data, _, _ = await self.export(**args)
        flow = data['runs'][0]['annual']['2035']['flows']['ELC001']
        self.assertAlmostEqual(flow['residual'], -7.0001)
        self.assertEqual(flow['status'], 'deficit')
        path = self.case / 'view/RYTCM.json'
        table = read(path)
        del table['UBT_y']['REF']
        write(path, table)
        data, _, _ = await self.export(**args)
        flow = data['runs'][0]['annual']['2035']['flows']['ELC001']
        self.assertEqual(flow['status'], 'incomplete')
        self.assertIsNone(flow['residual'])
        self.assertIn('UBT_y', flow['missing'])

    async def test_invalid_or_unsolved_selection_writes_nothing(self):
        for kwargs in [dict(runs=['REF', 'REF']), dict(runs=['../REF']), dict(runs=['REF'], years=[1990]),
                       dict(runs=['REF'], year=2025, years=[2030]), dict(runs=['REF'], commodity='NOT_HERE'),
                       dict(runs=['REF'], emission='NOT_HERE')]:
            with self.subTest(kwargs=kwargs), self.assertRaises(ToolError):
                await self.mcp.call_tool('export_dashboard', kwargs)
        self.ws.model().invalidate('REF')
        with self.assertRaisesRegex(ToolError, '(?i)solve'):
            await self.mcp.call_tool('export_dashboard', {'runs': ['REF']})
        self.assertFalse(list(self.home.rglob('*.html')))

    async def test_exports_are_unique_and_model_text_is_inert(self):
        model = self.ws.model()
        marker = '</script><img src=x onerror=alert(1)>'
        model.config['osy-casename'] = marker
        model.save_config()
        first, text, a = await self.export(runs=['REF'], year=2030)
        _, _, b = await self.export(runs=['REF'], year=2035)
        self.assertEqual(first['model'], marker)
        self.assertNotIn(marker, text)
        self.assertNotEqual(a['files'], b['files'])
        self.assertEqual(Path(a['files'][0]).read_text(encoding='utf-8'), text)

    async def test_experiment_uses_saved_trials_and_reports_failures(self):
        experiment = record(self.ws, 'experiments', dict(name='Monte Carlo', run='REF', seed=17,
                            metric={'variable': 'OV'}, rows=[{'trial': 1, 'metric': 0, 'values': [1]},
                            {'trial': 2, 'error': 'infeasible', 'values': [2]},
                            {'trial': 3, 'metric': -5, 'values': [3]}, {'trial': 4, 'metric': 1, 'values': [4]}]))
        data, _, _ = await self.export('export_experiment_figure', experiment_id=experiment['id'], metric_unit='USD')
        self.assertEqual(data['seed'], 17)
        self.assertEqual(data['unit'], 'USD')
        self.assertEqual(data['scores'], [-5, 0, 1])
        self.assertEqual(data['failed'], 1)
        self.assertEqual(data['median'], 0)
        with self.assertRaisesRegex(ToolError, 'record ID'):
            await self.mcp.call_tool('export_experiment_figure', {'experiment_id': '../', 'metric_unit': 'USD'})

    def browser(self, text, probe):
        if not shutil.which('chromium'):
            self.skipTest('optional local Chromium smoke test')
        file = self.home / 'check.html'
        file.write_text(text.replace('</body>', '<script>'+probe+'</script></body>'), encoding='utf-8')
        result = subprocess.run(['chromium', '--headless', '--disable-background-networking', '--no-first-run',
                                 '--disable-gpu', '--window-size=390,840', f'--user-data-dir={self.home / "browser"}',
                                 '--dump-dom', file.as_uri()],
                                capture_output=True, text=True, check=True, timeout=20)
        return result.stdout[-250:]

    async def test_offline_browser_switches_views_and_years(self):
        _, text, _ = await self.export(runs=['REF', 'RETRG'], years=[2035, 2030], commodity='ELC001', emission='CO2')
        dom = self.browser(text, '''
        const svgWidth=document.querySelector('svg').getBoundingClientRect().width;
        const results = [document.querySelectorAll('svg path').length, svgWidth>0 && svgWidth<=innerWidth];
        const headings=Array.from(document.querySelectorAll('svg text'));
        const position=label=>headings.find(h=>h.textContent===label).getBoundingClientRect().left;
        results.push(position('Production')<position('Uses'));
        const switchTo = (id, v) => {const sel=document.getElementById(id); sel.value=v; sel.dispatchEvent(new Event('change'))};
        switchTo('view','Capacity'); switchTo('unit','GW');
        results.push(document.querySelector('main').textContent.includes('32.5085'));
        switchTo('view','Emissions');
        results.push(document.querySelector('main').textContent.includes('41417.3032'));
        switchTo('year','2030');
        results.push(!document.querySelector('main').textContent.includes('41417.3032'));
        document.body.replaceChildren('probe: '+results.join(','));''')
        self.assertIn('probe: 5,true,true,true,true,true', dom)

    async def test_deterministic_trials_sort_without_accumulating_charts(self):
        experiment = record(self.ws, 'experiments', dict(name='Sensitivity analysis', run='REF',
                            metric={'variable': 'OV'}, rows=[{'trial': 1, 'metric': 7, 'values': [1]},
                            {'trial': 2, 'metric': 4, 'values': [2]}]))
        _, text, _ = await self.export('export_experiment_figure', experiment_id=experiment['id'], metric_unit='USD')
        dom = self.browser(text, '''
        const s=document.querySelector('select'); s.selectedIndex=1; s.dispatchEvent(new Event('change'));
        const cells=document.querySelectorAll('td.bar');
        document.body.replaceChildren('probe: '+cells.length+','+cells[0].parentNode.cells[0].textContent);''')
        self.assertIn('probe: 2,2', dom)

    async def test_monte_carlo_only_plots_successful_trials(self):
        exp = dict(name='Monte Carlo', run='REF', metric={'variable':'OV'}, seed=7,
                   rows=[{'trial':1, 'values':[3], 'metric':-2}, {'trial':2, 'values':[5], 'error':'failed'}])
        bad = record(self.ws, 'experiments', exp)
        with self.assertRaisesRegex(ToolError, 'successful'):
            await self.mcp.call_tool('export_experiment_figure', {'experiment_id':bad['id'], 'metric_unit':'USD'})
        exp['rows'].append({'trial':3, 'values':[9], 'metric':12})
        good = record(self.ws, 'experiments', exp)
        _, text, _ = await self.export('export_experiment_figure', experiment_id=good['id'], metric_unit='USD')
        dom = self.browser(text, '''
        const slider=document.querySelector('input'); slider.value=99; slider.dispatchEvent(new Event('input'));
        document.body.replaceChildren('probe: '+document.querySelector('output').textContent);''')
        self.assertIn('probe: P99: 12 USD (rank 2 of 2)', dom)
