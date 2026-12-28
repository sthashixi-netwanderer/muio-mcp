"""Local study reports via independent headless Craft MCP processes."""
import asyncio
import csv
import html
import io
import json
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import Field

import bridge_platform
from experiments import Metric, measure_with_unit
from analytics import check_units
from analysis_tools import active, effective
from workspace import move_new, read


async def create(document, path, text, table, title):
    program = {'xlsx': 'grid', 'docx': 'word', 'pdf': 'pdf'}[document]
    args = ['mcp']
    if program != 'grid':
        args += ['--automation-read-root', str(path.parent), '--automation-write-root', str(path.parent)]
    command = shutil.which(program + 'craft-cli')
    if not command:
        raise ValueError(f'Missing {program}craft-cli for {document}. Check system_health or request JSON/CSV/Markdown/HTML.')
    params = StdioServerParameters(command=command, args=args)
    async with stdio_client(params) as streams, ClientSession(*streams) as client:
        await client.initialize()

        async def call(name, **kwargs):
            response = await client.call_tool(name, kwargs)
            if response.isError:
                raise ValueError(f'{program}craft {name}: {response.content[0].text}')
            return response.structuredContent

        if document == 'xlsx':
            await call('new_workbook')
            await call('write_range', range='A1', values=table, parse=False)
            await call('format_range', range='A1:E1', bold=True, fontColor='#FFFFFF', fillColor='#125968')
            await call('execute_command', command='home.autofitColumnWidth', params={'cols': 'A:E'})
            await call('insert_chart', range=f'A1:B{len(table)}', at='F2', type='column', title=title)
            await call('save_workbook', path=str(path))
        elif document == 'docx':
            await call('new_document')
            await call('type_text', text=text, paragraphs=True)
            await call('save_document', path=str(path))
        else:
            doc = await call('doc_create', **{'from': 'text', 'text': text})
            await call('doc_save', doc=doc['doc'], path=str(path))
        if not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f'No {document} output')


async def build(formats, dest, text, table, title):
    await asyncio.gather(*(create(fmt, dest / ('study.' + fmt), text, table, title) for fmt in formats))


def network(config):
    lines = ['flowchart LR']
    nodes = {}
    for section, key in [('tech', 'Tech'), ('comm', 'Comm'), ('emis', 'Emis'), ('stg', 'Stg')]:
        for item in config['osy-' + section]:
            code = re.sub(r'[^\w .-]', '_', item[key])
            node = 'n' + str(len(nodes))
            nodes[item[key + 'Id']] = node
            lines.append(f'    {node}["{code}"]' if key == 'Tech' else f'    {node}(["{code}"])')
    for tech in config['osy-tech']:
        node = nodes[tech['TechId']]
        for k in tech['IAR']:
            lines.append(f'    {nodes[k]} --> {node}')
        for k in tech['OAR']:
            lines.append(f'    {node} --> {nodes[k]}')
        for k in tech['EAR']:
            lines.append(f'    {node} -.-> {nodes[k]}')
    for stg in config['osy-stg']:
        if stg['TTS']:
            lines.append(f"    {nodes[stg['TTS']]} --> {nodes[stg['StgId']]}")
        if stg['TFS']:
            lines.append(f"    {nodes[stg['StgId']]} --> {nodes[stg['TFS']]}")
    return '\n'.join(lines)


def parameter_differences(model, left, right, sample_limit=25):
    a = effective(model, left)
    b = effective(model, right)
    count = 0
    sample = []
    for parameter in sorted(set(a) | set(b)):
        for identity in sorted(set(a.get(parameter, {})) | set(b.get(parameter, {})), key=str):
            left_values = a.get(parameter, {}).get(identity, {})
            right_values = b.get(parameter, {}).get(identity, {})
            for column in sorted(set(left_values) | set(right_values), key=str):
                if left_values.get(column) != right_values.get(column):
                    count += 1
                    if len(sample) < sample_limit:
                        sample.append({
                            'parameter': parameter, 'dimensions': dict(identity), 'column': column,
                            'left': left_values.get(column), 'right': right_values.get(column),
                        })
    return {'count': count, 'sample': sample}


def matching_experiments(ws, model, manifests, requested=None):
    root = ws.exchange / 'experiments'
    if requested is not None and (len(requested) > 25 or len(set(requested)) != len(requested)):
        raise ValueError('Choose up to 25 distinct experiment IDs')
    matches = []
    for path in root.glob('*/record.json'):
        if path.is_symlink() or path.parent.is_symlink() or (requested is not None and path.parent.name not in requested):
            continue
        try:
            record = read(path)
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or record.get('id') != path.parent.name:
            continue
        run = record.get('run')
        if not model.study_id or record.get('study_id') != model.study_id or run not in manifests:
            continue
        origin = record.get('manifest') or {}
        current = manifests[run]
        if (not isinstance(origin, dict) or origin.get('study_id') != model.study_id or origin.get('run') != run
                or origin.get('scenario_order') != current['scenario_order'] or not isinstance(origin.get('fingerprints'), dict)):
            continue
        if not all(origin.get('fingerprints', {}).get(k) == current['fingerprints'][k]
                   for k in ('model_sha256', 'effective_inputs_sha256', 'formulation_sha256')):
            continue
        matches.append(record)
    if requested is not None and {r['id'] for r in matches} != set(requested):
        raise ValueError('Each requested experiment must match this study, a selected run and its current inputs')
    matches.sort(key=lambda item: item.get('created') or '', reverse=True)
    return matches if requested is not None else matches[:5]


def register(api):
    ws = api.workspace

    @api.tool
    def energy_network() -> api.Result:
        """Return a Mermaid diagram of input, output, storage and emission connections. Arrows are structural."""
        return {'mermaid': network(ws.model().config)}

    @api.tool
    def export_report(runs: Annotated[list[str], Field(min_length=1, max_length=30)], variable: str = 'OV',
                      year: int | None = None, filters: dict[str, str | int] | None = None,
                      aggregate: Literal['single', 'sum', 'mean', 'min', 'max'] = 'single',
                      formats: list[Literal['xlsx', 'pdf', 'docx', 'csv', 'md', 'json', 'html']] | None = None,
                      experiment_ids: list[str] | None = None) -> api.Result:
        """Write comparison reports and a Mermaid diagram. Includes five recent experiments matching the study, runs and inputs. Use experiment_ids=[] to omit or specify up to 25 IDs."""
        model = ws.model()
        if variable == 'OV':
            year, filters = None, None
        metric = Metric(variable=variable, year=year, filters=filters, aggregate=aggregate)
        if len(set(runs)) != len(runs):
            raise ValueError('Choose distinct runs')
        title = 'Full-horizon objective' if variable == 'OV' else f'{variable} {year or ""} ({aggregate})'
        table = [['Run', title, 'Change vs ' + runs[0], 'Scenario order', 'Result status']]
        manifests = {}
        rows = []
        baseline = None
        for run in runs:
            manifest = bridge_platform.current_manifest(model, run, ws.revision)
            if manifest['status'] == 'stale':
                raise ValueError(f'Stale results for {run}. Solve again before reporting.')
            manifests[run] = manifest
            score, unit = measure_with_unit(model, run, metric)
            if baseline is None:
                baseline = score
                baseline_unit = unit
                if unit:
                    title += f' [{unit}]'
                    table[0][1] = title
            else:
                check_units(baseline_unit, unit)
            order = active(model, run)
            try:
                objective = model.result(run, 'OV')[0]['ObjectiveValue']
            except Exception:
                objective = None
            row = {
                'run': run, 'value': score, 'change': score - baseline, 'scenario_order': order,
                'scenarios': ' > '.join(order), 'objective': objective,
                'manifest': manifest.get('saved_manifest'), 'result_status': manifest['status'],
            }
            rows.append(row)
            table.append([run, score, score - baseline, row['scenarios'], row['result_status']])

        source_entries = []
        sources_path = model.path / 'provenance.json'
        if sources_path.exists():
            for entry in read(sources_path):
                source = entry.get('source', {})
                source_entries.append({
                    'publisher': source.get('publisher'), 'url': source.get('url'),
                    'citation': source.get('citation'), 'unit': source.get('unit'),
                    'uncertainty': source.get('uncertainty'),
                })

        differences = {run: parameter_differences(model, runs[0], run) for run in runs[1:]}
        validation = None
        try:
            with ws.stage(discard=True, inputs_only=True) as staged:
                report = api.generate_data(staged, runs[0]).validateInputs(runs[0])
                text = re.sub('<[^>]+>', '', report['msg'])
                checks = re.findall(r'CHECK (\d+): (Success|Error)', text)
                failed = [int(number) for number, status in checks if status == 'Error']
                validation = {
                    'run': runs[0], 'valid': report.get('status_code') == 'success' and not failed and
                    {int(n) for n, _ in checks} == set(range(1, 11)),
                    'failed_checks': failed, 'report': text[:4000],
                    'scope': 'Baseline run regenerated on a disposable copy; other runs were not regenerated.',
                }
        except Exception as error:
            validation = {'run': runs[0], 'valid': None, 'error': str(error)[:1000]}

        experiments_appendix = [{key: record.get(key) for key in ('id', 'name', 'created', 'run', 'summary')}
                                for record in matching_experiments(ws, model, manifests, experiment_ids)]

        payload = {
            'model': model.config.get('osy-casename'),
            'study_id': model.study_id,
            'description': model.config.get('osy-desc', ''),
            'currency': model.config.get('osy-currency'),
            'horizon': model.config.get('osy-years', []),
            'variable': variable, 'year': year, 'unit': baseline_unit, 'filters': filters or {}, 'aggregate': aggregate,
            'revision': ws.revision, 'generated_at': bridge_platform.now(),
            'rows': rows, 'parameter_differences': differences, 'validation': validation,
            'sources': source_entries, 'experiments': experiments_appendix,
            'scenario_definitions': model.config.get('osy-scenarios', []),
        }

        lines = [
            model.config['osy-casename'],
            'MUIO 5.7    |    Scenario comparison',
            '',
            'Model description',
            str(model.config.get('osy-desc', '')),
            f"Currency {model.config.get('osy-currency')}    Horizon {', '.join(model.config.get('osy-years', []))}",
            '',
            'Scenario definitions',
        ]
        for scenario in model.config.get('osy-scenarios', []):
            lines.append(f"{scenario.get('ScenarioId')}  {scenario.get('Scenario')}  {scenario.get('Desc', '')}")
        lines += ['', title, 'Filters ' + json.dumps(filters or {}), 'Model revision ' + str(ws.revision), '',
                  'Values are in model units. Changes are relative to ' + runs[0] + '.', '']
        for row in rows:
            run = row['run']
            lines.extend([run, f"Value {row['value']:.10g}     Change {row['change']:+.10g}",
                          'Scenarios ' + row['scenarios'], ''])
        lines += ['Parameter differences vs ' + runs[0]]
        for run, diff in differences.items():
            lines.append(f'{run}: {diff["count"]} differing effective cells')
            for item in diff['sample'][:10]:
                lines.append(f"  {item['parameter']} {item['dimensions']} {item['column']}: {item['left']} -> {item['right']}")
        lines += ['', 'Validation']
        if validation:
            if validation.get('valid') is None:
                lines.append(f"{validation.get('run')}: unavailable ({validation.get('error')})")
            else:
                lines.append(f"{validation['run']}: {'valid' if validation['valid'] else 'invalid'}; failed checks {validation['failed_checks']}")
        lines += ['', 'Solver configuration']
        for row in rows:
            manifest = row.get('manifest') or {}
            lines.append(
                f"{row['run']}: {row['result_status']} solver={manifest.get('solver', 'unknown')} version={manifest.get('solver_version')} "
                f"objective={row.get('objective')} scenarios={row['scenarios']}")
        lines += ['', 'Sensitivity experiments']
        if experiments_appendix:
            for item in experiments_appendix:
                lines.append(f"{item.get('id')}  {item.get('name')}  {item.get('summary')}")
        else:
            lines.append('No matching experiments for the selected runs.')
        if source_entries:
            lines += ['', 'Data sources']
            for source in source_entries:
                lines.append(str(source.get('publisher')) + '  ' + str(source.get('url') or source.get('citation') or ''))

        markdown = [
            f"# {model.config['osy-casename']}",
            '',
            '## Model description',
            str(model.config.get('osy-desc', '')),
            '',
            f"Currency: {model.config.get('osy-currency')}  ",
            f"Horizon: {', '.join(model.config.get('osy-years', []))}",
            '',
            '## Scenario comparison',
            '',
            f"Metric: `{title}`  ",
            f"Filters: `{json.dumps(filters or {})}`  ",
            f"Model revision: `{ws.revision}`",
            '',
            '| Run | Value | Change vs ' + runs[0] + ' | Objective | Scenario order |',
            '|---|---:|---:|---:|---|',
        ]
        for row in rows:
            markdown.append(
                f"| {row['run']} | {row['value']:.10g} | {row['change']:+.10g} | {row.get('objective')} | {row['scenarios']} |")
        markdown += ['', '## Parameter differences vs ' + runs[0], '']
        for run, diff in differences.items():
            markdown.append(f'- {run}: {diff["count"]} differing effective cells')
            for item in diff['sample']:
                markdown.append(
                    f"  - `{item['parameter']}` {json.dumps(item['dimensions'])} `{item['column']}`: {item['left']} -> {item['right']}")
        markdown += ['', '## Validation', '']
        if validation:
            markdown.append(f"- {validation.get('run')}: valid={validation.get('valid')} failed_checks={validation.get('failed_checks', [])}")
        markdown += ['', '## Solver configuration', '']
        for row in rows:
            manifest = row.get('manifest') or {}
            markdown.append(
                f"- {row['run']}: {row['result_status']}, solver `{manifest.get('solver')}` version `{manifest.get('solver_version')}` scenarios `{row['scenarios']}`")
        markdown += ['', '## Sensitivity experiments', '']
        if experiments_appendix:
            for item in experiments_appendix:
                markdown.append(f"- `{item.get('id')}` {item.get('name')} summary={json.dumps(item.get('summary'))}")
        else:
            markdown.append('No matching experiments for the selected runs.')
        if source_entries:
            markdown += ['', '## Data sources', '']
            for source in source_entries:
                markdown.append(f"- {source.get('publisher')} {source.get('url') or source.get('citation') or ''}")

        selected = sorted(set(formats or ['xlsx', 'docx', 'pdf', 'csv', 'md', 'json', 'html']))
        root = ws.exchange / 'reports'
        root.mkdir(parents=True, exist_ok=True)
        dest = root / token_hex(12)
        with TemporaryDirectory(dir=root) as tmp:
            staging = Path(tmp) / 'study'
            staging.mkdir()
            (staging / 'network.mmd').write_text(network(model.config), encoding='utf-8')
            if 'csv' in selected:
                buffer = io.StringIO()
                writer = csv.writer(buffer)
                writer.writerows(table)
                (staging / 'study.csv').write_text(buffer.getvalue(), encoding='utf-8')
            if 'md' in selected:
                (staging / 'study.md').write_text('\n'.join(markdown) + '\n', encoding='utf-8')
            if 'json' in selected:
                (staging / 'study.json').write_text(json.dumps(payload, indent=2, allow_nan=False), encoding='utf-8')
            if 'html' in selected:
                body_rows = ''.join(
                    '<tr>' + ''.join(f'<td>{html.escape(str(value))}</td>' for value in row) + '</tr>' for row in table)
                body = ''.join(f'<p>{html.escape(line)}</p>' if line else '' for line in lines)
                (staging / 'study.html').write_text(
                    '<!doctype html><html><head><meta charset="utf-8"><title>' + html.escape(title) +
                    '</title><style>body{font-family:system-ui;margin:2rem}table{border-collapse:collapse}td,th{border:1px solid #999;padding:.3rem .6rem}</style></head><body><h1>' +
                    html.escape(str(model.config['osy-casename'])) + '</h1><table>' + body_rows + '</table>' + body +
                    '</body></html>', encoding='utf-8')
            craft_formats = [fmt for fmt in selected if fmt in ('xlsx', 'docx', 'pdf')]
            if craft_formats:
                # FastMCP invokes synchronous handlers on its event loop. Give nested clients a separate loop.
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(asyncio.run, build(craft_formats, staging, '\n'.join(lines), table, title)).result()
            move_new(staging, dest)
        if len(json.dumps(payload)) > 50000:
            payload = {'study_id': model.study_id, 'payload_truncated': True, 'revision': ws.revision,
                       'result_states': {name: item['status'] for name, item in manifests.items()}}
        return {'files': [str(path) for path in sorted(dest.iterdir())], 'observations': len(runs), 'payload': payload}
