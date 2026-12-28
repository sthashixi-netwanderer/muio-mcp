"""Deterministic, script-free SVG and HTML for caller-supplied research data."""
import json
import math
import re
import statistics
import textwrap
from html import escape
from typing import Literal
from xml.etree import ElementTree as ET

from research_metrics import frontier, knee


Chart = Literal['tornado', 'fan', 'box', 'heatmap', 'pareto', 'waterfall', 'macc', 'stacked']
FIELDS = {
    'tornado': 'label low high', 'fan': 'x samples', 'box': 'label samples',
    'heatmap': 'label series value', 'stacked': 'label series value',
    'pareto': 'label emissions objective', 'waterfall': 'label value',
    'macc': 'label avoided abatement_cost',
}
INK, MUTED, GRID = '#183541', '#45616c', '#d4e1e5'
TEAL, ORANGE, BLUE = '#00756b', '#b44816', '#265690'
PALETTE = [TEAL, '#dc8331', BLUE, '#91669d', '#69b6ad', '#89364e', '#83953b', '#5d7188']


def check_text(value, name, limit):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit or
            re.search(r'[\x00-\x1f\ud800-\udfff\ufffe\uffff]', value)):
        raise ValueError(f'Supply {name} as 1–{limit} printable characters')
    return value.strip()


def check_number(value, name):
    if type(value) not in (float, int) or not (value == 0 or 1e-100 <= abs(value) <= 1e100):
        raise ValueError(f'Expected a finite number for {name}; rescale extreme magnitudes')


def validate(chart, rows, baseline, x_unit):
    if (chart in ('tornado', 'waterfall')) != (baseline is not None):
        raise ValueError('Supply baseline for tornado and waterfall only')
    if baseline is not None:
        check_number(baseline, 'baseline')
    if (chart in ('fan', 'pareto', 'macc')) != (x_unit is not None):
        raise ValueError('Supply x_unit for fan, pareto and macc only')
    limit = {'fan': 250, 'pareto': 500, 'heatmap': 500, 'stacked': 240}.get(chart, 40)
    if not (2 if chart in ('fan', 'pareto') else 1) <= len(rows) <= limit:
        raise ValueError(f'Check row count for {chart} (maximum {limit}; fan and pareto need at least two)')
    fields = FIELDS[chart].split()
    seen = set()
    count = 0
    for row in rows:
        if row.keys() != set(fields):
            raise ValueError(f'Each {chart} row must contain exactly: {FIELDS[chart]}')
        for key, value in row.items():
            if key in ('label', 'series'):
                row[key] = check_text(value, key, 32)
            elif key == 'samples':
                if not isinstance(value, list) or len(value) < 2:
                    raise ValueError('Supply at least two samples per distribution')
                count += len(value)
                if count > 100000:
                    raise ValueError('Limit the figure to 100,000 samples')
                for v in value:
                    check_number(v, key)
            else:
                check_number(value, key)
        identity = row[fields[0]], row.get('series')
        if identity in seen:
            raise ValueError(f'Duplicate {chart} observation; use distinct labels, cells or x values')
        seen.add(identity)
        if chart == 'macc' and row['avoided'] <= 0:
            raise ValueError('Each measure must have positive avoided emissions')


def node(parent, tag, text=None, **attrs):
    def attr(v):
        return f'{v:.5f}'.rstrip('0').rstrip('.') if isinstance(v, float) else str(v)
    child = ET.SubElement(parent, tag, {k.replace('_', '-'): attr(v) for k, v in attrs.items()})
    child.text = text
    return child


class Plot:
    """Coordinates are in print-independent SVG viewBox units. All data stays in text or metadata."""
    def __init__(self, args):
        self.args = args
        self.unit = args['metric_unit']
        self.width = 1040
        self.left, self.right = 164, 963
        self.top = 118
        self.bottom = self.top + 355
        self.root = ET.Element('svg', xmlns='http://www.w3.org/2000/svg', role='img',
                               fill=INK, **{'font-family': 'Arial, sans-serif'})
        node(self.root, 'title', args['title'])
        self.desc = node(self.root, 'desc')
        self.metadata = node(self.root, 'metadata')
        node(self.root, 'rect', x=0, y=0, width='100%', height='100%', fill='white')
        self.text(32, 43, args['title'], size=25, bold=True, room=974)

    def fmt(self, value):
        return format(value, f".{self.args['digits']}g") if value else '0'

    def text(self, x, y, text, anchor='start', size=16, color=INK, bold=False, room=None):
        t = node(self.root, 'text', str(text), x=x, y=y, text_anchor=anchor, font_size=size,
                 fill=color, font_weight=700 if bold else 400)
        # Constrain unusually wide strings without truncating identifiers.
        def em(c):
            if ord(c) > 255 or c in 'MW@mw':
                return 1
            if c in ' .,:;il|':
                return .31
            return .8 if c.isupper() else .59

        if room and sum(map(em, str(text)))*size > room:
            t.attrib.update(textLength=str(room), lengthAdjust='spacingAndGlyphs')
        return t

    def line(self, x1, y1, x2, y2, color=GRID, weight=1, **attrs):
        node(self.root, 'line', x1=x1, y1=y1, x2=x2, y2=y2, stroke=color, stroke_width=weight, **attrs)

    def rect(self, x1, y1, x2, y2, color, tip=None):
        r = node(self.root, 'rect', x=min(x1, x2), y=min(y1, y2), width=abs(x2-x1), height=abs(y2-y1), fill=color)
        if tip is not None:
            node(r, 'title', tip)

    def dot(self, x, y, color, tip, radius=5):
        point = node(self.root, 'circle', cx=x, cy=y, r=radius, fill=color, stroke='white', stroke_width=1.4)
        node(point, 'title', tip)

    def heading(self, text):
        self.text(32, 77, text, size=17, color=MUTED, room=974)

    def legend(self, entries, top):
        for i, (label, color) in enumerate(entries):
            x, y = 45+326*(i % 3), top+28*(i//3)
            self.rect(x, y-12, x+14, y+2, color)
            self.text(x+23, y, label, room=282)
        return top + 28*math.ceil(len(entries)/3)

    def axis(self, values, horizontal=False):
        lo, hi = min(values), max(values)
        if lo == hi:
            pad = abs(lo)*.1 if lo else 1
            lo, hi = lo-pad, hi+pad
        span = hi-lo
        if span < max(abs(lo), abs(hi))*1e-12:
            raise ValueError('Axis span too small for reliable labels. Plot changes from a reference value')

        def scale(value):
            fraction = (value-lo)/span
            if horizontal:
                return self.left + fraction*(self.right-self.left)
            return self.bottom - fraction*(self.bottom-self.top)

        # Round tick positions to a readable step while preserving exact data limits.
        base = 10 ** math.floor(math.log10(span/5))
        step = next(s*base for s in (1, 2, 2.5, 5, 10, 20) if s*base >= span/6)
        ticks = [i*step for i in range(math.ceil(lo/step-1e-9), math.floor(hi/step+1e-9)+1)]
        for digits in range(self.args['digits'], 17):
            labels = [format(v, f'.{digits}g') for v in ticks]
            if len(set(labels)) == len(ticks):
                break
        for v, label in zip(ticks, labels):
            p = scale(v)
            color = MUTED if v == 0 else GRID
            if horizontal:
                self.line(p, self.top, p, self.bottom, color)
                self.text(p, self.bottom+25, label, 'middle', color=MUTED, room=108)
            else:
                self.line(self.left, p, self.right, p, color)
                self.text(self.left-14, p+5, label, 'end', color=MUTED, room=134)
        return scale

    def finish(self, table, note, end):
        self.desc.text = note
        data = dict(version=1, arguments=self.args, table=table, method=note)
        self.metadata.text = json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False)
        self.line(32, end, self.width-32, end)
        for line in textwrap.wrap(note, 106):
            end += 23
            self.text(32, end, line, size=15, color=MUTED, room=974)
        end += 26
        self.text(32, end, 'Source: '+self.args['source'], size=14, color=MUTED, room=974)
        height = end + 26
        self.root.attrib.update(width=str(self.width), height=str(height), viewBox=f'0 0 {self.width} {height}')
        return ET.tostring(self.root, encoding='unicode'), table


def intervals(plot, rows, chart, baseline):
    """Horizontal intervals use a common linear axis, including zero for totals."""
    plot.left = 265
    plot.right = 951
    unit = plot.unit
    if chart == 'tornado':
        rows = sorted(rows, key=lambda r: -abs(r['high']-r['low']))
        table = [['Factor', f'Low input ({unit})', f'High input ({unit})', f'Span ({unit})']]
        for r in rows:
            table.append([r['label'], r['low'], r['high'], abs(r['high']-r['low'])])
        extent = [baseline] + [v for row in table[1:] for v in row[1:3]]
        plot.heading(f'Tornado  /  {unit}     ·     Baseline {plot.fmt(baseline)}     ·     Upper bar: low input     ·     Lower bar: high input')
        note = 'Ranked by absolute response span. Each bar starts at the common baseline. Low and high refer to the input settings.'
    elif chart == 'waterfall':
        table = [['Component', f'From ({unit})', f'Change ({unit})', f'To ({unit})'], ['Start', 0, baseline, baseline]]
        values = [baseline]
        for r in rows:
            values.append(r['value'])
            table.append([r['label'], table[-1][-1], r['value'], math.fsum(values)])
        total = table[-1][-1]
        table.append(['End', 0, total, total])
        extent = [0] + [r[-1] for r in table[1:]]
        plot.heading(f'Waterfall  /  {unit}     ·     Start {plot.fmt(baseline)}     ·     End {plot.fmt(total)}')
        note = 'Start and end show totals from zero. Intermediate bars show signed changes in the supplied order.'
    else:
        table = distributions(rows, 'label', unit)
        extent = [v for row in table[1:] for v in (row[2], row[-1])]
        plot.heading(f'Sample distributions  /  {unit}')
        note = 'Boxes span P25–P75 with the median marked. Whiskers show the sample minimum and maximum. Percentiles use inclusive linear interpolation.'
    plot.bottom = plot.top + 50*(len(table)-1)
    x = plot.axis(extent, horizontal=True)
    if chart == 'tornado':
        plot.line(x(baseline), plot.top, x(baseline), plot.bottom, INK, 2, stroke_dasharray='5 4')
    for i, row in enumerate(table[1:]):
        y = plot.top + i*50 + 25
        plot.text(plot.left-18, y+5, row[0], 'end', room=218)
        if chart == 'tornado':
            for v, offset, color, name in [(row[1], -8, BLUE, 'Low'), (row[2], 8, ORANGE, 'High')]:
                tip = f'{name} input: {v} {unit}'
                plot.rect(x(baseline), y+offset-6, x(v), y+offset+6, color, tip)
                plot.dot(x(v), y+offset, color, tip, 4)
        elif chart == 'waterfall':
            _, start, change, end = row
            total = i in (0, len(table)-2)
            color = BLUE if total else TEAL if change >= 0 else ORANGE
            plot.rect(x(start), y-12, x(end), y+12, color, f'{start} → {end} {unit}')
            if i < len(table)-2:
                plot.line(x(end), y+12, x(end), y+38, MUTED, stroke_dasharray='3 2')
            label = plot.text(x(end), y+5, ('+' if not total and change > 0 else '')+plot.fmt(change),
                              'middle', 14, bold=True, room=120)
            # Keep the number readable over either the bar or the white page.
            label.attrib.update(stroke='white', **{'stroke-width': '4', 'paint-order': 'stroke'})
        else:
            name, n, low, _, q1, med, q3, _, high = row
            plot.line(x(low), y, x(high), y, INK, 2)
            for v in (low, high):
                plot.line(x(v), y-7, x(v), y+7, INK, 2)
            plot.rect(x(q1), y-12, x(q3), y+12, '#75c3ba', f'{name}: n={n}, median {med} {unit}')
            plot.line(x(med), y-13, x(med), y+13, INK, 3)
    return plot.finish(table, note, plot.bottom+49)


def distributions(rows, key, unit):
    table = [[key.capitalize(), 'n', f'Min ({unit})', 'P05', 'P25', 'Median', 'P75', 'P95', f'Max ({unit})']]
    for r in rows:
        samples = r['samples']
        q = statistics.quantiles(samples, n=20, method='inclusive')
        table.append([r[key], len(samples), min(samples), q[0], q[4], q[9], q[14], q[18], max(samples)])
    return table


def curve(plot, rows, chart, x_unit):
    def points(coords):
        return ' '.join(f'{x(a):.4f},{y(b):.4f}' for a, b in coords)

    if chart == 'fan':
        plot.heading(f'Uncertainty  /  {plot.unit}     ·     Outer band P05–P95     ·     Inner band P25–P75     ·     Median line')
        table = distributions(sorted(rows, key=lambda r: r['x']), 'x', plot.unit)
        table[0][0] = x_unit
        data = table[1:]
        x = plot.axis([r[0] for r in data], horizontal=True)
        y = plot.axis([v for r in data for v in (r[3], r[7])])
        for lo, hi, color in [(3, 7, '#c6e7e5'), (4, 6, '#67b9b4')]:
            band = [(r[0], r[lo]) for r in data] + [(r[0], r[hi]) for r in reversed(data)]
            node(plot.root, 'polygon', points=points(band), fill=color, fill_opacity=.85)
        node(plot.root, 'polyline', points=points((r[0], r[5]) for r in data), fill='none', stroke=INK, stroke_width=3)
        for r in data:
            plot.dot(x(r[0]), y(r[5]), INK, f'{r[0]}: median {r[5]} {plot.unit}, n={r[1]}')
        note = 'Pointwise sample percentiles use inclusive linear interpolation. Lines connect sampled positions; the bands do not describe joint trajectory probabilities.'
        xlabel = x_unit
    else:
        data = [dict(r, trial=i) for i, r in enumerate(rows)]
        frontier(data, 'trial')
        candidate = knee(data)
        ordered = sorted(data, key=lambda r: r['emissions'])
        efficient = [(r['emissions'], r['objective']) for r in ordered if r['nondominated']]
        x = plot.axis([r['emissions'] for r in data], horizontal=True)
        y = plot.axis([r['objective'] for r in data])
        node(plot.root, 'polyline', points=points(efficient), fill='none', stroke=TEAL, stroke_width=2.5)
        table = [['Case', f'Emissions ({x_unit})', f'Objective ({plot.unit})', 'Classification']]
        for r in sorted(data, key=lambda r: (r['nondominated'], r['trial'] == candidate)):
            label, a, b = r['label'], r['emissions'], r['objective']
            status, color, radius = ('Frontier', TEAL, 6) if r['nondominated'] else ('Dominated', '#879ba5', 5)
            if r['trial'] == candidate:
                status, color, radius = 'Candidate knee', ORANGE, 9
            plot.dot(x(a), y(b), color, f'{label}: {a} {x_unit}, {b} {plot.unit} · {status}', radius)
            table.append([label, a, b, status])
        caption = 'No distinct knee' if candidate is None else 'Candidate knee: '+rows[candidate]['label']
        plot.heading(f'Objective  /  {plot.unit}     ·     {caption}')
        xlabel = f'Emissions ({x_unit})'
        note = 'Both axes minimized. Connected points are nondominated among the supplied cases. The knee marks the largest positive normalized gain over the endpoint chord. Intermediate points may be infeasible.'
    plot.text((plot.left+plot.right)/2, plot.bottom+55, xlabel, 'middle', bold=True, room=750)
    return plot.finish(table, note, plot.bottom+78)


def macc(plot, rows, x_unit):
    plot.heading(f'Marginal abatement cost  /  {plot.unit}')
    table = [['Measure', f'Avoided ({x_unit})', f'Cost ({plot.unit})', f'Cumulative ({x_unit})']]
    legend = []
    ordered = sorted(rows, key=lambda r: r['abatement_cost'])
    x = plot.axis([0, math.fsum(r['avoided'] for r in rows)], horizontal=True)
    y = plot.axis([0] + [r['abatement_cost'] for r in rows])
    start = 0
    for i, r in enumerate(ordered):
        name, amount, cost = r['label'], r['avoided'], r['abatement_cost']
        end = start + amount
        if x(end)-x(start) < .01:
            raise ValueError('Abatement measure too narrow to render. Group smaller measures')
        tip = f'{name}: {amount} {x_unit} at {cost} {plot.unit}'
        color = TEAL if cost > 0 else ORANGE if cost < 0 else INK
        plot.rect(x(start), y(0), x(end), y(cost), color, tip)
        plot.line(x(start), y(0), x(start), y(cost), 'white')
        if not cost:
            plot.line(x(start), y(0), x(end), y(0), INK, 3)
        if x(end)-x(start) >= 22:
            inside = abs(y(cost)-y(0)) > 28
            position = (y(cost)+y(0))/2+5 if inside else y(cost)-9
            plot.text((x(start)+x(end))/2, position, str(i+1), 'middle', 14, 'white' if inside else INK, bold=True)
        legend.append((f'{i+1}. {name}', color))
        table.append([legend[-1][0], amount, cost, end])
        start = end
    plot.text((plot.left+plot.right)/2, plot.bottom+55, f'Cumulative avoided emissions ({x_unit})', 'middle', bold=True, room=820)
    note = 'Widths represent positive reductions, ordered by cost per unit. Cumulative reductions assume independent, additive measures.'
    return plot.finish(table, note, plot.legend(legend, plot.bottom+95))


def matrix(plot, rows, chart):
    labels = list(dict.fromkeys(r['label'] for r in rows))
    series = list(dict.fromkeys(r['series'] for r in rows))
    cells = {(r['label'], r['series']): r['value'] for r in rows}
    if len(cells) != len(labels)*len(series):
        raise ValueError('Supply a complete matrix. Enter explicit zeros only for measured zeros')
    if chart == 'heatmap':
        if len(labels) > 40 or len(series) > 16:
            raise ValueError('Limit heatmaps to 40 labels and 16 series')
        plot.left = 266
        step = max(152, 728/len(series))
        plot.width = max(plot.width, int(plot.left+step*len(series)+40))
        limit = max(map(abs, cells.values()))
        plot.heading(f'Heatmap  /  {plot.unit}     ·     Range −{plot.fmt(limit)} to +{plot.fmt(limit)}     ·     White at zero')
        table = [['Group', 'Series', plot.unit]]
        for j, name in enumerate(series):
            plot.text(plot.left+(j+.5)*step, plot.top, name, 'middle', bold=True, room=step-14)
        for i, label in enumerate(labels):
            y = plot.top+16+i*49
            plot.text(plot.left-18, y+29, label, 'end', room=218)
            for j, name in enumerate(series):
                x = plot.left+j*step
                v = cells[label, name]
                f = abs(v)/(limit or 1)
                rgb = (0, 101, 102) if v >= 0 else (162, 57, 15)
                color = '#'+''.join(f'{round(255+(c-255)*f):02x}' for c in rgb)
                plot.rect(x, y, x+step-2, y+47, color, f'{label} · {name}: {v} {plot.unit}')
                plot.text(x+step/2, y+29, plot.fmt(v), 'middle', color='white' if f > .7 else INK, room=step-12)
                table.append([label, name, v])
        note = 'Color intensity scales linearly with magnitude relative to the largest absolute observation. Orange indicates negative values and teal positive values.'
        return plot.finish(table, note, plot.top+39+49*len(labels))

    if len(series) > len(PALETTE) or len(labels) > 30:
        raise ValueError('Limit stacked charts to 30 groups and 8 series')
    plot.heading(f'Stacked contributions  /  {plot.unit}')
    step = max(102, 800/len(labels))
    plot.right = plot.left+step*len(labels)
    plot.width = max(plot.width, int(plot.right+40))
    table = [['Group', 'Series', plot.unit, 'From', 'To']]
    for label in labels:
        totals = {True: 0, False: 0}
        for name in series:
            v = cells[label, name]
            start = totals[v >= 0]
            totals[v >= 0] += v
            table.append([label, name, v, start, totals[v >= 0]])
    y = plot.axis([0]+[r[-1] for r in table[1:]])
    for label, name, v, start, end in table[1:]:
        cx = plot.left+(labels.index(label)+.5)*step
        half = min(86, step*.35)
        plot.rect(cx-half, y(start), cx+half, y(end), PALETTE[series.index(name)], f'{label} · {name}: {v} {plot.unit}')
    for i, label in enumerate(labels):
        plot.text(plot.left+(i+.5)*step, plot.bottom+26, label, 'middle', room=step-10)
    note = 'Positive and negative contributions accumulate separately from zero. Groups and series follow first appearance in the supplied data.'
    return plot.finish(table, note, plot.legend(list(zip(series, PALETTE)), plot.bottom+64))


def render_publication(*, chart, title, metric_unit, rows, x_unit, baseline, source, digits):
    rows = [dict(row) for row in rows]
    validate(chart, rows, baseline, x_unit)
    title = check_text(title, 'title', 100)
    if x_unit is not None:
        x_unit = check_text(x_unit, 'x_unit', 48)
    args = dict(chart=chart, title=title, metric_unit=check_text(metric_unit, 'metric_unit', 48),
                rows=rows, x_unit=x_unit, baseline=baseline, source=check_text(source, 'source', 160), digits=digits)
    plot = Plot(args)
    if chart in ('tornado', 'waterfall', 'box'):
        svg, table = intervals(plot, rows, chart, baseline)
    elif chart in ('fan', 'pareto'):
        svg, table = curve(plot, rows, chart, x_unit)
    elif chart == 'macc':
        svg, table = macc(plot, rows, x_unit)
    else:
        svg, table = matrix(plot, rows, chart)

    def tr(row, tag):
        return '<tr>'+''.join(f'<{tag}>{escape(str(v))}</{tag}>' for v in row)+'</tr>'

    html = f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{escape(title)}</title><style>
body{{font:16px/1.5 system-ui,sans-serif;margin:0;color:{INK};background:#f4f7f8}}
main{{max-width:1160px;margin:auto;background:white;padding:clamp(12px,3vw,40px)}}
section{{overflow:auto}}svg{{display:block;max-width:100%;min-width:{round(plot.width*.76)}px;height:auto;margin:auto}}
table{{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}}
th,td{{padding:8px 14px;text-align:right;white-space:nowrap;border-bottom:1px solid {GRID}}}
th:first-child,td:first-child{{text-align:left}}th{{background:#eef5f6}}
details{{margin:24px 0}}summary{{cursor:pointer;font-weight:600}}pre{{white-space:pre-wrap;overflow-wrap:anywhere}}
@media print{{main{{padding:0}}details{{display:none}}svg{{min-width:0}}}}
</style></head><body><main><section>{svg}</section>
<section><table><thead>{tr(table[0], 'th')}</thead><tbody>{''.join(tr(r, 'td') for r in table[1:])}</tbody></table></section>
<details><summary>Reproduce with export_research_figure</summary><pre>{escape(json.dumps(args, sort_keys=True, indent=2, ensure_ascii=False))}</pre></details>
</main></body></html>'''
    return html, svg
