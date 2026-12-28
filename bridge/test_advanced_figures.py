"""Exercise the public publication tool in a disposable profile."""
import asyncio
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree as ET

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

import figures
from workspace import Workspace


CASES = {
    'tornado': dict(baseline=100, rows=[dict(label='Demand', low=98, high=103),
                                      dict(label='Yield', low=125, high=80)]),
    'fan': dict(x_unit='year', rows=[dict(x=2040, samples=[1, 2, 3]),
                                    dict(x=2025, samples=[0, 10, 20, 30, 40]), dict(x=2030, samples=[2, 2])]),
    'box': dict(rows=[dict(label='REF', samples=[40, 30, 10, 0, 20]), dict(label='Low', samples=[-1, -1])]),
    'heatmap': dict(rows=[dict(label=label, series=series, value=value) for label, series, value in
                          [('REF', 'Wind', 0), ('REF', 'Gas', -1), ('Policy', 'Wind', 2), ('Policy', 'Gas', 0)]]),
    'pareto': dict(x_unit='kt CO₂', rows=[dict(label=label, emissions=x, objective=y) for label, x, y in
                                          [('A', 0, 10), ('B', 2, 3), ('C', 10, 0), ('D', 3, 5)]]),
    'waterfall': dict(baseline=10, rows=[dict(label='Fuel', value=-14), dict(label='Grid', value=5)]),
    'macc': dict(metric_unit='USD/t', x_unit='t', rows=[dict(label='Heat', avoided=3, abatement_cost=5),
                                                       dict(label='Retrofit', avoided=1, abatement_cost=-8)]),
    'stacked': dict(metric_unit='PJ', rows=[dict(label='2030', series=s, value=v)
                                            for s, v in [('Wind', 4), ('Gas', 3), ('Exports', -2)]]),
}
NS = '{http://www.w3.org/2000/svg}'


class PublicationFigures(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict('os.environ', XDG_DATA_HOME=str(self.home)):
            self.ws = Workspace()
        self.mcp = FastMCP('Research figure tests')
        figures.register(SimpleNamespace(workspace=self.ws, Result=dict[str, object],
                                         tool=self.mcp.tool(structured_output=True)))

    async def export(self, chart, **overrides):
        args = dict(chart=chart, title='Costs & benefits', metric_unit='USD', source='Trial 3')
        args.update(CASES[chart])
        args.update(overrides)
        _, response = await self.mcp.call_tool('export_research_figure', args)
        html, svg = map(Path, response['files'])
        self.assertEqual([html.suffix, svg.suffix], ['.html', '.svg'])
        self.assertTrue(all(p.resolve().is_relative_to(self.ws.exchange / 'figures') for p in (html, svg)))
        self.assertEqual(response['uri'], html.as_uri())
        self.assertEqual(response['bytes'], html.stat().st_size + svg.stat().st_size)
        root = ET.parse(svg).getroot()
        self.assertEqual(root.tag, NS + 'svg')
        self.assertIn(svg.read_text(), html.read_text())
        self.assertIn(args['metric_unit'], ' '.join(t.text for t in root.iter(NS + 'text')))
        if 'x_unit' in args:
            self.assertIn(args['x_unit'], ' '.join(t.text for t in root.iter(NS + 'text')))
        return html, svg, root

    async def test_repeatable_files_with_replay_and_inert_labels(self):
        title = '</title><script>alert(1)</script> & CO₂'
        html, svg, root = await self.export('box', title=title, digits=4)
        self.assertEqual(root.findtext(NS + 'title'), title)
        self.assertNotIn('<script', html.read_text())
        args = json.loads(root.findtext(NS + 'metadata'))['arguments']
        self.assertEqual(args['rows'], CASES['box']['rows'])
        self.assertEqual(args['digits'], 4)
        _, replay = await self.mcp.call_tool('export_research_figure', args)
        other = Path(replay['files'][1])
        self.assertNotEqual(svg, other)
        self.assertEqual(svg.read_bytes(), other.read_bytes())
        self.assertEqual(html.read_bytes(), Path(replay['files'][0]).read_bytes())

    async def test_waterfall_html_replay_keeps_original_inputs(self):
        html, _, root = await self.export('waterfall', rows=[dict(value=4, label='Solar')])
        args = json.loads(root.findtext(NS + 'metadata'))['arguments']
        _, replay = await self.mcp.call_tool('export_research_figure', args)
        self.assertEqual(html.read_bytes(), Path(replay['files'][0]).read_bytes())

    async def test_sensitivity_order_and_uncertainty_statistics(self):
        _, _, tornado = await self.export('tornado')
        labels = [t.text for t in tornado.iter(NS + 'text')]
        self.assertLess(labels.index('Yield'), labels.index('Demand'))
        for chart in ('fan', 'box'):
            _, _, root = await self.export(chart)
            table = json.loads(root.findtext(NS + 'metadata'))['table']
            self.assertEqual(table[1], [2025 if chart == 'fan' else 'REF', 5, 0, 2, 10, 20, 30, 38, 40])
            if chart == 'fan':
                self.assertEqual(len(list(root.iter(NS + 'polygon'))), 2)

    async def test_pareto_marks_only_sampled_knee_and_excludes_dominated(self):
        _, _, root = await self.export('pareto')
        table = json.loads(root.findtext(NS + 'metadata'))['table']
        self.assertIn(['B', 2, 3, 'Candidate knee'], table)
        self.assertIn(['D', 3, 5, 'Dominated'], table)
        _, _, two = await self.export('pareto', rows=CASES['pareto']['rows'][:2])
        self.assertNotIn('Candidate knee', json.loads(two.findtext(NS + 'metadata'))['table'][1][-1])

    async def test_signed_changes_stacks_and_macc_geometry(self):
        _, _, waterfall = await self.export('waterfall')
        table = json.loads(waterfall.findtext(NS + 'metadata'))['table']
        self.assertIn(['Fuel', 10, -14, -4], table)
        self.assertIn(['Grid', -4, 5, 1], table)
        _, _, stacked = await self.export('stacked')
        table = json.loads(stacked.findtext(NS + 'metadata'))['table']
        self.assertIn(['2030', 'Gas', 3, 4, 7], table)
        self.assertIn(['2030', 'Exports', -2, 0, -2], table)
        _, _, macc = await self.export('macc')
        bars = [r for r in macc.iter(NS + 'rect') if r.find(NS + 'title') is not None]
        self.assertIn('Retrofit', bars[0].findtext(NS + 'title'))
        legend = ' '.join(t.text for t in macc.iter(NS + 'text'))
        self.assertIn('Retrofit', legend)
        self.assertIn('Heat', legend)
        self.assertAlmostEqual(float(bars[1].get('width')) / float(bars[0].get('width')), 3, places=4)
        self.assertGreater(float(bars[0].get('y')), float(bars[1].get('y')))

    async def test_matrix_zero_is_neutral_and_missing_rejected(self):
        _, _, heatmap = await self.export('heatmap')
        cells = [r for r in heatmap.iter(NS + 'rect') if r.find(NS + 'title') is not None]
        self.assertEqual(len(cells), 4)
        self.assertEqual(cells[0].get('fill'), cells[3].get('fill'))
        self.assertEqual(len(set(c.get('fill') for c in cells)), 3)
        with self.assertRaisesRegex(ToolError, 'complete'):
            await self.export('heatmap', rows=CASES['heatmap']['rows'][:-1])

    async def test_invalid_inputs_write_nothing(self):
        for chart, changes in [
            ('fan', dict(x_unit=' ')), ('fan', dict(rows=CASES['fan']['rows'][:1] * 2)),
            ('box', dict(rows=[dict(label='a', samples=[False, 3])])),
            ('box', dict(rows=[dict(label='a', samples=[3])])), ('box', dict(metric_unit=' ')),
            ('box', dict(title='bad\x01')), ('tornado', dict(baseline=None)), ('tornado', dict(baseline=True)),
            ('waterfall', dict(rows=[dict(label='x', value=float('inf'))])), ('pareto', dict(x_unit=None)),
            ('macc', dict(rows=[dict(label='a', avoided=0, abatement_cost=1)])),
            ('heatmap', dict(rows=CASES['heatmap']['rows'] * 2)), ('stacked', dict(rows=[])),
            ('stacked', dict(rows=[dict(label='x', series='z', value=1, unit='GWh')])),
        ]:
            with self.subTest(chart=chart, changes=changes), self.assertRaises(ToolError):
                await self.export(chart, **changes)
        self.assertFalse(list(self.home.rglob('*.html')) + list(self.home.rglob('*.svg')))

    async def test_refuses_redirected_output_directory(self):
        self.ws.exchange.mkdir(parents=True)
        (self.ws.exchange / 'figures').symlink_to(self.home, target_is_directory=True)
        with self.assertRaisesRegex(ToolError, 'local figures directory'):
            await self.export('box')
        self.assertFalse(list(self.home.rglob('*.svg')))

    async def test_offline_chromium_renders_all_charts(self):
        if not (shutil.which('chromium') and shutil.which('node')) or subprocess.run(
                ['node', '-e', 'require.resolve("playwright")'], capture_output=True).returncode:
            self.skipTest('Chromium and Node Playwright required')
        urls = []
        for chart in CASES:
            html, svg, _ = await self.export(chart)
            urls.extend([html.as_uri(), svg.as_uri()])
        html, svg, _ = await self.export('stacked', title='G'*61, source='G'*98,
                                         rows=[dict(label='G'*32, series='G'*28, value=0)])
        urls.extend([html.as_uri(), svg.as_uri()])
        program = r'''
        const assert = require('node:assert/strict');
        (async () => {
          const browser = await require('playwright').chromium.launch({executablePath: process.argv[1]});
          try {
            const page = await browser.newPage({offline:true, viewport:{width:390, height:800}});
            const errors = [];
            page.on('request', r => { if (!r.url().startsWith('file:')) errors.push(r.url()) });
            page.on('pageerror', e => errors.push(e.message));
            for (const url of process.argv.slice(2)) {
              await page.goto(url);
              const ok = await page.evaluate(() => {
                const svg = document.querySelector('svg'), box = svg.viewBox.baseVal;
                return svg.getBoundingClientRect().width >= 740 && svg.querySelectorAll('text').length >= 5 &&
                  [...svg.querySelectorAll('text')].every(t => {
                    const b = t.getBBox();
                    return b.width > 0 && b.x >= 0 && b.y >= 0 && b.x+b.width <= box.width && b.y+b.height <= box.height;
                  }) && (!location.pathname.endsWith('.html') ||
                    (document.querySelector('tbody tr') && document.documentElement.scrollWidth <= innerWidth));
              });
              assert.ok(ok, url);
            }
            assert.deepEqual(errors, []);
          } finally { await browser.close() }
        })().catch(e => { console.error(e); process.exitCode=1 });'''
        result = await asyncio.to_thread(subprocess.run, ['node', '-e', program, shutil.which('chromium'), *urls],
                                         capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr)
