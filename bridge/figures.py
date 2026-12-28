"""Offline, self-contained research figures from saved MUIO results."""
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from typing import Annotated

from pydantic import Field, StrictFloat, StrictInt

from analysis_tools import active, effective
from analytics import is_number, resolve_commodity, resolve_emission, selected_years
from history import folder, now
from publication_figures import Chart, render_publication
from workspace import move_new, read, unique


# Only annual production/use. The similarly named PBT/UBT pivots can occur
# in *both* annual and timeslice files in older snapshots.
PIVOTS = {'R': ('OV',), 'RYTCM': ('PBT_y', 'UBT_y'), 'RYTC': ('ITNC', 'ITTC'),
          'RYCTs': ('D',), 'RYT': ('TCA',), 'RYTE': ('ATE',)}
FLOWS = {'PBT_y': ('production', 'OAR'), 'UBT_y': ('use', 'IAR'),
         'ITNC': ('new_capacity', 'INCR'), 'ITTC': ('total_capacity', 'ITCR')}


def unit(item, key='UnitId'):
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'Missing {key}. Check model units before exporting')
    return re.sub(r'<sup>([+-]?\d+)</sup>', r'^\1', value.strip())


def pivots(model):
    tables = {}
    for name, variables in PIVOTS.items():
        path = model.view / f'{name}.json'
        data = read(path) if path.is_file() else {}
        for variable in variables:
            tables[variable] = data.get(variable, {})
    return tables


def grouped(rows, column, variable, *dimensions):
    """Sum reported cells across modes/slices, rejecting duplicate observations."""
    groups = defaultdict(list)
    seen = set()
    for row in rows:
        if column not in row:
            continue  # MUIO pivots are sparse, notably one ITNC row per year.
        identity = tuple(sorted((k, v) for k, v in row.items() if not k.isdecimal()))
        if identity in seen or not is_number(row[column]):
            raise ValueError(f'Duplicate or invalid {variable} cell in {column}. Inspect results')
        seen.add(identity)
        groups[tuple(row[k] for k in dimensions)].append(row[column])
    result = defaultdict(dict)
    for (code, *tech), values in groups.items():
        result[code][tech[0] if tech else variable] = math.fsum(values)
    return result


def balance(comm, cells, inputs, linked, column):
    code, key = comm['Comm'], comm['CommId']
    flow = {'unit': unit(comm), 'missing': []}
    for variable, (name, relation) in FLOWS.items():
        entries = cells[variable].get(code, {})
        flow[name] = entries
        if not entries and key in linked[relation]:
            flow['missing'].append(variable)

    accumulated = inputs['AAD'].get(key, {}).get(column)
    if not is_number(accumulated):
        flow['missing'].append('AAD')
        accumulated = None
    demand = cells['D'].get(code, {}).get('D')
    level = comm.get('BalanceLevel', 'Ts')
    source = 'D'
    if demand is None and level == 'Se':
        # MUIO saves Demand for timeslice commodities only. The seasonal
        # constraint uses SpecifiedAnnualDemand * SpecifiedDemandProfile.
        sad = inputs['SAD'].get(key, {}).get(column)
        profiles = [row.get(column) for row in inputs['SDP'][key]]
        if is_number(sad) and profiles and all(map(is_number, profiles)):
            demand = sad * math.fsum(profiles)
        source = 'SAD × SDP'
    if demand is None and level == 'An':
        demand = 0
        source = 'annual only'
    if demand is None:
        flow['missing'].append(source)
    flow.update(accumulated=accumulated, demand=demand, demand_source=source)
    production = math.fsum(flow['production'].values())
    withdrawals = [v for field in ('use', 'new_capacity', 'total_capacity') for v in flow[field].values()]
    if flow['missing']:
        return dict(flow, residual=None, status='incomplete')
    out = math.fsum([*withdrawals, accumulated, demand])
    residual = round(production - out, 12)
    tolerance = max(0.0001, 1e-6 * max(abs(production), abs(out)))
    status = 'balanced' if abs(residual) <= tolerance else 'surplus' if residual > 0 else 'deficit'
    return dict(flow, residual=residual, tolerance=tolerance, status=status, inflow=production, outflow=out)


def run_data(model, tables, run, years, commodities, emissions):
    order = active(model, run)
    rows = {var: by_run.get(run, []) for var, by_run in tables.items()}
    if (len(rows['OV']) != 1 or not is_number(rows['OV'][0].get('ObjectiveValue'))
            or not rows['PBT_y'] or not rows['TCA']):
        raise ValueError(f'Missing or ambiguous result for {run}. Solve the run with CBC first')
    techs = unique(model.config['osy-tech'], 'Tech')
    linked = {rel: {c for t in techs.values() for c in t.get(rel, [])} for _, rel in FLOWS.values()}
    effective_inputs = effective(model, run)
    inputs = {p: {dict(identity)['CommId']: row for identity, row in effective_inputs.get(p, {}).items()}
              for p in ('AAD', 'SAD')}
    inputs['SDP'] = defaultdict(list)
    for identity, row in effective_inputs.get('SDP', {}).items():
        inputs['SDP'][dict(identity)['CommId']].append(row)

    annual = {}
    for year in years:
        column = str(year)
        cells = {v: grouped(rows[v], column, v, 'Comm', 'Tech') for v in FLOWS}
        cells['D'] = grouped(rows['D'], column, 'D', 'Comm')
        flows = {c['Comm']: balance(c, cells, inputs, linked, column) for c in commodities}
        capacity = defaultdict(dict)
        for code, entry in grouped(rows['TCA'], column, 'TCA', 'Tech').items():
            capacity[unit(techs[code], 'CapUnitId')][code] = entry['TCA']
        totals = grouped(rows['ATE'], column, 'ATE', 'Emi')
        pollutants = {e['Emis']: {'unit': unit(e), 'value': totals.get(e['Emis'], {}).get('ATE')}
                      for e in emissions}
        annual[column] = dict(flows=flows, capacity=capacity, emissions=pollutants)
    return dict(name=run, scenarios=order, objective=rows['OV'][0]['ObjectiveValue'], annual=annual,
                result_status=model.result_status(run))


def figures_directory(ws):
    root = ws.exchange / 'figures'
    if root.is_symlink():
        raise ValueError('Expected a local figures directory')
    root.mkdir(parents=True, exist_ok=True)
    return root


def save(ws, kind, data):
    data['generated_at'] = now()
    # No model strings enter markup or executable script. Escaping '<' keeps
    # HTML's raw-text parser inside the JSON block even for literal end tags.
    encoded = json.dumps(data, allow_nan=False, separators=(',', ':')).replace('<', r'\u003c')
    if len(encoded) > 16 * 1024 * 1024:
        raise ValueError('Figure data exceeds 16 MiB. Select fewer runs, years or commodities')
    root = figures_directory(ws)
    file = root / f'{kind}-{token_hex(12)}.html'
    with TemporaryDirectory(dir=root) as tmp:
        staged = Path(tmp) / file.name
        staged.write_text(HTML.replace('__PAYLOAD__', encoded), encoding='utf-8')
        move_new(staged, file)
    return {'files': [str(file)], 'uri': file.as_uri(), 'bytes': file.stat().st_size,
            'model': data['model'], 'source_revision': data['revision']}


def register(api):
    ws = api.workspace

    @api.tool
    def export_research_figure(chart: Chart, title: str, metric_unit: str,
                               rows: Annotated[list[dict], Field(min_length=1, max_length=500)],
                               x_unit: str | None = None, baseline: StrictFloat | None = None,
                               source: str = 'Caller-supplied observations',
                               digits: Annotated[StrictInt, Field(ge=2, le=8)] = 5) -> api.Result:
        """Export offline HTML and SVG from supplied observations. Give a title, metric unit and source.
        Row fields: tornado (label, low, high), waterfall (label, value), both require baseline;
        box (label, samples); heatmap or stacked (label, series, value); fan (x, samples),
        pareto (label, emissions, objective) or macc (label, avoided, abatement_cost) require x_unit.
        Use independent, additive MACC measures. Digits sets display precision. No unit conversion or solves."""
        html, svg = render_publication(chart=chart, title=title, metric_unit=metric_unit, rows=rows,
                                       x_unit=x_unit, baseline=baseline, source=source, digits=digits)
        root = figures_directory(ws)
        dest = root / f'{chart}-{token_hex(12)}'
        # Publish both formats together; a failed write must not expose half a pair.
        with TemporaryDirectory(dir=root) as tmp:
            staged = Path(tmp) / 'export'
            staged.mkdir()
            (staged / 'figure.html').write_text(html, encoding='utf-8')
            (staged / 'figure.svg').write_text(svg, encoding='utf-8')
            move_new(staged, dest)
        files = [dest / 'figure.html', dest / 'figure.svg']
        return dict(files=list(map(str, files)), uri=files[0].as_uri(), bytes=sum(p.stat().st_size for p in files))

    @api.tool
    def export_dashboard(runs: Annotated[list[str], Field(min_length=1, max_length=20)],
                         year: int | None = None, years: list[int] | None = None,
                         commodity: str | None = None, emission: str | None = None) -> api.Result:
        """Export offline interactive HTML: commodity Sankey and balance, generation, capacity and emissions by run. Use saved CBC runs, year OR years, optional commodity/emission code or ID. Returns local files and URI."""
        model = ws.model()
        if len(set(runs)) != len(runs):
            raise ValueError('Choose distinct runs')
        if years is not None and (year is not None or not years or len(set(years)) != len(years)):
            raise ValueError('Supply year or a nonempty list of distinct years')
        selected = selected_years(model, year, years)
        comms = [resolve_commodity(model, commodity)] if commodity else model.config['osy-comm']
        emis = [resolve_emission(model, emission)] if emission else model.config['osy-emis']
        if not comms or commodity == '' or emission == '':
            raise ValueError('Choose a valid commodity or emission')
        unique(comms, 'Comm')
        unique(emis, 'Emis')
        tables = pivots(model)
        series = [run_data(model, tables, run, selected, comms, emis) for run in runs]
        counts = Counter(f['status'] for item in series for entry in item['annual'].values()
                         for f in entry['flows'].values())
        data = dict(model=model.config['osy-casename'], revision=ws.revision, years=selected, runs=series,
                    commodities={c['Comm']: c.get('Desc', '') for c in comms})
        return dict(save(ws, 'dashboard', data), balance_counts=dict(counts), runs=runs, years=selected)

    @api.tool
    def export_experiment_figure(experiment_id: str, metric_unit: Annotated[str, Field(min_length=1, max_length=100)]) -> api.Result:
        """Export a saved Monte Carlo distribution or sensitivity/search trial comparison as offline HTML. State the metric unit explicitly (e.g. USD or ratio)."""
        source = folder(ws, 'experiments', experiment_id) / 'record.json'
        if source.is_symlink() or not metric_unit.strip():
            raise ValueError('Expected a local record and an explicit metric unit')
        study = read(source)
        scores = sorted(r['metric'] for r in study['rows'] if 'error' not in r and is_number(r.get('metric')))
        if len(scores) < 2:
            raise ValueError('At least two successful trials are required for comparison')
        data = {key: study.get(key) for key in ('name', 'model', 'run', 'id', 'created', 'seed', 'metric',
                                                'scenarios', 'targets', 'distributions')}
        data.update(revision=study['model_revision'], scores=scores, failed=len(study['rows']) - len(scores),
                    median=statistics.median(scores), unit=metric_unit.strip(),
                    trials=[{k: r.get(k) for k in ('trial', 'values', 'metric', 'error')} for r in study['rows']])
        return dict(save(ws, 'experiment', data), successful=len(scores), failed=data['failed'], median=data['median'])


HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>MUIO results</title>
<style>
*{box-sizing:border-box}body{font:16px/1.5 system-ui,sans-serif;color:#183541;background:#f4f7f8;margin:0;
font-variant-numeric:tabular-nums;overflow-wrap:anywhere}article{max-width:1200px;margin:auto;padding:clamp(14px,4vw,48px)}
header,nav{display:flex;flex-wrap:wrap;gap:14px;align-items:center}header{justify-content:space-between}
h1,h2,p{margin:0 0 .6rem}h1{font-size:clamp(22px,4vw,32px)}h2{font-size:22px}p,footer{color:#47606b}
nav{margin:20px 0;align-items:end}label{font-weight:600;font-size:14px;max-width:100%}
select,button{border:1px solid #9caeb5;background:white;color:inherit;border-radius:5px;font:16px system-ui;
display:block;min-height:42px;max-width:100%;padding:7px 12px;margin-top:4px;cursor:pointer}
button{background:#115965;color:white;border-color:#115965}button:hover{background:#104551}
main{background:white;padding:clamp(12px,3vw,30px);border:1px solid #d6e0e3;border-radius:8px}
.scroll{overflow:auto;margin:14px 0}svg{display:block;width:100%;font:15px system-ui;fill:#183541}
path:hover,path:focus{fill-opacity:1}table{border-collapse:collapse;width:100%;font-size:15px}
td,th{padding:9px 10px;text-align:left;border-bottom:1px solid #e1e9ec}th{background:#edf3f5}
td:last-child,th:last-child{text-align:right;white-space:nowrap}summary{cursor:pointer;font-weight:600}
.status{color:#075b4b;background:#e7f6f1;padding:10px 14px}.warn{background:#fff2dd;color:#7c3c00}
.bar{width:45%;min-width:120px}.axis{position:relative;height:18px;background:#f2f5f6}
.axis i{display:block;position:absolute;height:100%;background:#167676}.axis i.negative{background:#ae5326}
footer{font-size:14px;margin:18px 0}input[type=range]{width:min(340px,100%);display:block;accent-color:#167676}
@media(max-width:600px){nav{gap:10px}label{flex:1 1 135px;min-width:0}select{width:100%}td,th{padding:7px}}
@media print{button{display:none}article,main{padding:0;border:none}.scroll{overflow:visible}svg{min-width:0}}
</style></head><body><article>
<header><h1 id="title">MUIO results</h1><button id="download">Download data (JSON)</button></header>
<nav aria-label="Figure settings"></nav><main aria-live="polite"></main><footer></footer>
<noscript>Enable JavaScript to explore the data stored in this file.</noscript></article>
<script type="application/json" id="data">__PAYLOAD__</script>
<script>
'use strict';
const $ = id => document.getElementById(id);
const data = JSON.parse($('data').textContent), main = document.querySelector('main');
const nav = document.querySelector('nav'), footer = document.querySelector('footer');
document.title = $('title').textContent = 'MUIO / ' + data.model;
footer.textContent = `Revision ${data.revision} · Exported ${data.generated_at}`;
$('download').onclick = () => {
  const url = URL.createObjectURL(new Blob([$('data').textContent], {type:'application/json'}));
  const a = document.createElement('a'); a.href=url; a.download='muio-results.json'; a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
};
function add(parent, tag, text, cls) {
  const el=document.createElement(tag);
  if (text != null) el.textContent=text;
  if (cls) el.className=cls;
  parent.append(el); return el;
}
function svg(parent, tag, attrs, text) {
  const el=document.createElementNS('http://www.w3.org/2000/svg',tag);
  for (const [key,value] of Object.entries(attrs)) el.setAttribute(key,value);
  if (text != null) el.textContent=text;
  parent.append(el); return el;
}
const fmt = n => n == null ? 'No data' : String(Number(n.toPrecision(10)));
function table(parent, columns, rows) {
  const grid=add(add(parent,'div',null,'scroll'),'table');
  const head=add(add(grid,'thead'),'tr');
  for (const key of columns) add(head,'th',key);
  const body=add(grid,'tbody');
  for (const row of rows) {
    const tr=add(body,'tr');
    for (const value of row) add(tr,'td',value ?? 'No data');
  }
  return body;
}
function bars(columns, rows, unit, parent=main) {
  if (!rows.length) {add(parent,'p','No reported observations for this selection.'); return;}
  const values=rows.map(r=>r.at(-1));
  const low=values.reduce((m,n)=>Math.min(m,n??0),0), high=values.reduce((m,n)=>Math.max(m,n??0),0);
  const scale=100/(high-low||1);
  const body=table(parent,[...columns,'Relative to zero',unit],rows.map(r=>[...r.slice(0,-1),'',fmt(r.at(-1))]));
  values.forEach((n,i)=>{
    const cell=body.rows[i].cells[columns.length]; cell.className='bar';
    if (n==null) return;
    const track=add(cell,'div',null,'axis');
    const bar=add(track,'i',null,n<0?'negative':'');
    bar.style.left=(Math.min(0,n)-low)*scale+'%'; bar.style.width=Math.abs(n)*scale+'%';
    track.title=String(n)+' '+unit;
  });
}
function sankey(flow,code) {
  const entries=(map,suffix='')=>Object.entries(map).map(([k,v])=>[k+suffix,v]);
  const sorted=rows=>rows.sort((a,b)=>b[1]-a[1]);
  const left=sorted(entries(flow.production)), right=sorted([...entries(flow.use),...entries(flow.new_capacity,' · new capacity'),
    ...entries(flow.total_capacity,' · total capacity'),['Specified demand',flow.demand],['Accumulated demand',flow.accumulated]]);
  const ok=flow.status==='balanced';
  const note=flow.missing.length ? 'Incomplete balance. Missing: '+flow.missing.join(', ') :
    `${ok?'Within tolerance':flow.status} · In ${fmt(flow.inflow)} ${flow.unit} · Out ${fmt(flow.outflow)} ${flow.unit} · Residual ${fmt(flow.residual)} ${flow.unit} (±${fmt(flow.tolerance)})`;
  add(main,'p',note,ok?'status':'status warn');
  const signed=[...left,...right].some(([,v])=>v<0);
  if (signed) add(main,'p','Negative flows cannot be drawn as positive widths. See signed values below.','status warn');
  const compact=main.clientWidth<780;
  const sides=[left,right].map(rows=>rows.filter(([,v])=>v>0));
  const totals=sides.map(rows=>rows.reduce((n,r)=>n+r[1],0)), peak=Math.max(...totals);
  if (!peak) add(main,'p','No positive flows reported.');
  if (peak && !signed) {
    // Both sides share one linear scale. Leave the unmatched part of the
    // central node exposed instead of inventing a loss or supply link.
    const scale=230/peak, gap=42;
    const height=100+Math.max(...sides.map((rows,i)=>totals[i]*scale+gap*rows.length));
    const graph=svg(add(main,'div',null,'scroll'),'svg',{viewBox:`${compact?'220 0 560':'0 0 1000'} ${height}`,role:'img',
      'aria-label':`Sankey for ${code} in ${flow.unit}. Values in the flow table.`});
    const mid=height/2+18;
    svg(graph,'rect',{x:490,y:mid-115,width:20,height:230,fill:'#254957'});
    if (!compact) svg(graph,'text',{x:500,y:28,'text-anchor':'middle','font-weight':700},code+' · '+flow.unit);
    sides.forEach((rows,i)=>{
      const edge=i?750:250, center=i?510:490, color=i?'#3773a7':'#118170';
      const anchor=i?'start':'end', x=i?770:230;
      const headingAnchor=compact?(i?'end':'start'):anchor;
      svg(graph,'text',{x,y:28,'text-anchor':headingAnchor,'font-size':compact?24:15,'font-weight':700},i?'Uses':'Production');
      let offset=mid-totals[i]*scale/2;
      rows.forEach(([label,v],j)=>{
        const width=v*scale, y=offset+width/2, end=y+gap*(j-(rows.length-1)/2);
        const m=(edge+center)/2, h=width/2;
        const d=`M${edge} ${end-h} C${m} ${end-h} ${m} ${y-h} ${center} ${y-h} V${y+h} C${m} ${y+h} ${m} ${end+h} ${edge} ${end+h} Z`;
        const path=svg(graph,'path',{d,fill:color,'fill-opacity':.55,tabindex:0});
        svg(path,'title',{},`${label}: ${v} ${flow.unit}`);
        svg(graph,'rect',{x:edge-(i?0:9),y:end-width/2,width:9,height:width,fill:color});
        offset+=width;
        if (compact) return;
        const name=svg(graph,'text',{x,y:end-2,'text-anchor':anchor,'font-weight':600},label);
        if (name.getComputedTextLength()>225) {name.setAttribute('textLength',225);name.setAttribute('lengthAdjust','spacingAndGlyphs');}
        svg(graph,'text',{x,y:end+17,'text-anchor':anchor},fmt(v));
      });
    });
  }
  const detail=add(main,'details');detail.open=compact||signed||!peak;
  add(detail,'summary','Flow values and sources');
  table(detail,['Flow','Technology or demand',flow.unit],[...left.map(([k,v])=>['In',k,v]),...right.map(([k,v])=>['Out',k,v])]);
  add(detail,'p',`Annual production (PBT_y) minus use (UBT_y), new and total capacity inputs (ITNC, ITTC), specified demand (${flow.demand_source}) and accumulated annual demand (AAD). Modes and timeslices are summed once.`);
  add(main,'p','The widths show reported flows. Residuals can reflect rounding, permitted surplus, trade, storage or overlapping annual and subannual requirements. This annual check cannot establish solver feasibility or identify losses.');
}
function choose(id,label,choices,render) {
  const select=add(add(nav,'label',label),'select'); select.id=id;
  for (const choice of choices) select.add(new Option(choice,choice));
  select.onchange=render;
  return select;
}
function dashboard() {
  const runs=data.runs;
  const view=choose('view','Figure',['Energy flow','Generation','Capacity','Emissions'],render);
  const year=choose('year','Year',data.years,render);
  const run=choose('run','Run',runs.map(r=>r.name),render);
  const commodity=choose('commodity','Commodity',Object.keys(data.commodities),render);
  const units=new Set(runs.flatMap(r=>Object.values(r.annual).flatMap(a=>Object.keys(a.capacity))));
  const capacity=choose('unit','Capacity unit',units,render);
  const emission=choose('emission','Emission',Object.keys(runs[0].annual[year.value].emissions),render);
  for (const r of runs) add(footer,'div',`${r.name} · ${r.result_status} · Scenario order: ${r.scenarios.join(' → ')}`);
  add(footer,'div','Saved result pivots. Sparse cells are omitted. Missing observations are not measured zeros. Values use model units without conversion.');
  function render() {
    main.replaceChildren();
    const mode=view.value, code=commodity.value, y=year.value, key=emission.value;
    const annual=runs.map(r=>r.annual[y]);
    run.parentElement.hidden=mode!=='Energy flow';
    commodity.parentElement.hidden=!['Energy flow','Generation'].includes(mode);
    capacity.parentElement.hidden=mode!=='Capacity';
    emission.parentElement.hidden=mode!=='Emissions'||!key;
    const label=[code,data.commodities[code]].filter(Boolean).join(' · ');
    if (mode==='Energy flow') {
      add(main,'h2',`${label} / ${run.value} / ${y}`);
      sankey(annual[run.selectedIndex].flows[code],code);
    } else if (mode==='Emissions') {
      add(main,'h2',`Annual technology emissions / ${key} / ${y}`);
      if (!key) {add(main,'p','No emissions defined for this model.'); return;}
      add(main,'p','ATE summed across technologies for one emission. Negative contributions reduce the total.');
      bars(['Run'],runs.map((r,i)=>[r.name,annual[i].emissions[key].value]),annual[0].emissions[key].unit);
    } else {
      const gen=mode==='Generation';
      add(main,'h2',gen?`Production by technology / ${label} / ${y}`:`Installed capacity / ${y}`);
      add(main,'p',gen?'Annual output (PBT_y) by technology, summed across modes. Production can include conversion and imports.':'Total annual capacity (TCA). Only technologies in the selected capacity unit are compared.');
      const sets=annual.map(a=>gen?a.flows[code].production:a.capacity[capacity.value]||{});
      const techs=new Set(sets.flatMap(s=>Object.keys(s)));
      const rows=Array.from(techs).sort().flatMap(t=>runs.map((r,i)=>[t,r.name,sets[i][t]]));
      bars(['Technology','Run'],rows,gen?annual[0].flows[code].unit:capacity.value);
    }
  }
  render();
}
function experiment() {
  const scores=data.scores,n=scores.length;
  add(main,'h2',`${data.name} / ${data.run} / ${data.metric.variable} (${data.unit})`);
  add(main,'p',`${n} successful · ${data.failed} excluded · Median ${fmt(data.median)} ${data.unit}`,'status');
  const trials=data.trials.slice().sort((a,b)=>a.trial-b.trial);
  if (data.name==='Monte Carlo') {
    add(main,'p',`Empirical distribution of successful trials · Seed ${data.seed}. Percentiles use the nearest rank. Failed trials can bias the distribution.`);
    const slider=add(add(main,'label','Sample percentile'),'input');
    slider.type='range';slider.min=1;slider.max=100;slider.value=50;
    const output=add(main,'output');output.setAttribute('aria-live','polite');
    const graph=svg(add(main,'div',null,'scroll'),'svg',{viewBox:'0 0 900 310',role:'img','aria-label':'Cumulative fraction of trials by metric value'});
    const lo=scores[0],hi=scores[n-1],x=v=>lo===hi?450:90+720*(v-lo)/(hi-lo);
    for (const p of [0,25,50,75,100]) {
      const y=250-p*2.2;
      svg(graph,'line',{x1:90,x2:810,y1:y,y2:y,stroke:'#d3e1e6'});
      svg(graph,'text',{x:75,y:y+5,'text-anchor':'end'},p+'%');
    }
    for (const v of new Set([lo,hi])) svg(graph,'text',{x:x(v),y:280,'text-anchor':'middle'},fmt(v));
    const d=scores.map((v,i)=>`H${x(v)} V${250-220*(i+1)/n}`).join(' ');
    svg(graph,'path',{d:'M90 250 '+d+' H810',fill:'none',stroke:'#167676','stroke-width':3});
    const mark=svg(graph,'circle',{r:6,fill:'#ad4f18'});
    slider.oninput=()=>{
      const rank=Math.ceil(slider.value*n/100),v=scores[rank-1];
      output.textContent=`P${slider.value}: ${fmt(v)} ${data.unit} (rank ${rank} of ${n})`;
      mark.setAttribute('cx',x(v));mark.setAttribute('cy',250-220*rank/n);
    };
    slider.oninput();
  } else {
    add(main,'p','These trials use chosen input values. Their frequency does not estimate probability.');
    const order=choose('order','Sort trials',['Trial number','Lowest metric','Highest metric'],draw);
    const chart=add(main,'section');
    function draw() {
      chart.replaceChildren();
      const rows=trials.filter(t=>!t.error && t.metric!=null).map(t=>[t.trial,t.values.join(', '),t.metric]);
      if (order.selectedIndex) rows.sort((a,b)=>(a[2]-b[2])*(order.selectedIndex===1?1:-1));
      bars(['Trial','Inputs'],rows,data.unit,chart);
    }
    draw();
  }
  const details=add(main,'details');add(details,'summary','Trial values and assumptions');
  table(details,['Trial','Inputs','Error',data.unit],trials.map(t=>[t.trial,t.values.join(', '),t.error||'',t.error?null:t.metric]));
  add(details,'p','Metric: '+JSON.stringify(data.metric)+' · Unit supplied at export: '+data.unit);
  add(details,'p','Inputs: '+JSON.stringify(data.distributions||data.targets));
  add(footer,'div',`Experiment ${data.id} · Saved ${data.created}`);
}
if (data.runs) dashboard(); else experiment();
</script></body></html>'''
