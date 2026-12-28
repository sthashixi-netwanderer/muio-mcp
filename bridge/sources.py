"""Consent precedes every network call. Only catalog queries can produce a URL."""
import math
import re
import subprocess
import sys
from pathlib import Path
import time
from secrets import token_hex
from typing import Annotated

import httpx
from pydantic import Field, FiniteFloat

from history import now
from source_providers import CATALOG, catalog_entries, decode_response, parse_dataset, plan
from workspace import read, write


UNITS = [{'Wh':3.6e-12, 'kWh':3.6e-9, 'MWh':3.6e-6, 'GWh':0.0036, 'TWh':3.6, 'TJ':0.001, 'PJ':1, 'EJ':1000},
         {'kW':1e-6, 'MW':0.001, 'GW':1}, {'kg':0.001, 't':1, 'kt':1000, 'kTon':1000, 'Mt':1e6},
         {'USD':1, 'million USD':1e6, 'billion USD':1e9}, {'%':0.01, 'fraction':1}]


def download(url):
    # The local scraper follows redirects. Use a single direct request to the approved address.
    with httpx.stream('GET', url, timeout=25, follow_redirects=False, trust_env=False) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body) > 8_000_000:
                raise ValueError('Source exceeded the 8 MB limit')
        return decode_response(url, body)


def consent_backend():
    if sys.platform == 'win32':
        return 'MessageBoxW'
    if sys.platform == 'darwin':
        return 'osascript' if Path('/usr/bin/osascript').is_file() else None
    return 'zenity' if Path('/usr/bin/zenity').is_file() else None


def consent_command(message):
    # Always pass the preview as data, never interpolate it into executable code.
    if sys.platform == 'win32':
        script = ('import ctypes,sys; r=ctypes.windll.user32.MessageBoxW(None,sys.argv[1],'
                  '"MUIO data request — allow once?",0x124); sys.exit(0 if r==6 else 1)')
        # Launch the standard-library helper directly so timeout closes the dialog.
        return [sys._base_executable, '-I', '-c', script, message]
    if sys.platform == 'darwin':
        script = '''on run argv
        display dialog (item 1 of argv) with title "MUIO data request" buttons {"Decline", "Allow once"} default button "Decline" cancel button "Decline" giving up after 120
        if button returned of result is not "Allow once" then error number -128
        end run'''
        return ['/usr/bin/osascript', '-e', script, message]
    return ['/usr/bin/zenity', '--question', '--title=MUIO data request', '--no-markup',
            '--default-cancel', '--ok-label=Allow once', '--cancel-label=Decline',
            '--width=620', '--timeout=120', '--text=' + message]


def retrieve(request):
    message = (f"Allow one download from {request['publisher']}?\n\n"
               f"{request['series']} ({request['unit']}) for {request['country']}, "
               f"{request['start']}–{request['end']}\n\n{request['url']}\n\n"
               'Only the public query above will be sent. Results will be staged for review. '
               'The publisher may return a broader dataset. Only matching records will be retained.')
    try:
        result = subprocess.run(consent_command(message),
                                timeout=130, stdin=subprocess.DEVNULL, capture_output=True)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError('Consent dialog unavailable. No request sent') from error
    if result.returncode != 0:
        raise ValueError('No consent received. No request sent')
    approved = now()
    dataset = parse_dataset(request, download(request['url']))
    return dict(dataset, approved_at=approved, retrieved_at=now())


def factor(source, target):
    if source == target:
        return 1
    for group in UNITS:
        if source in group and target in group:
            return group[source]/group[target]
    raise ValueError('Incompatible units. Per-capita data requires a separate population calculation')


def quality(dataset, start=None, end=None):
    values = dataset['observations']
    if start is None:
        start = dataset.get('start', int(min(values)))
    if end is None:
        end = dataset.get('end', int(max(values)))
    if not 0 <= start <= end <= 9999 or end - start >= 1000:
        raise ValueError('Check an ordered interval of at most 1000 years')
    present = {int(y): v for y, v in values.items() if start <= int(y) <= end}
    missing = sorted(set(range(start, end + 1)) - present.keys())
    return dict(start=start, end=end, count=len(present), coverage_fraction=len(present)/(end - start + 1),
                missing_years=missing, zero_years=sorted(y for y, v in present.items() if v == 0),
                negative_years=sorted(y for y, v in present.items() if v < 0),
                minimum=min(present.values(), default=None), maximum=max(present.values(), default=None),
                unit=dataset['unit'], publisher=dataset['publisher'], citation=dataset['citation'],
                uncertainty=dataset['uncertainty'], observation_status={
                    y: v for y, v in dataset.get('observation_status', {}).items() if start <= int(y) <= end})


def compare(first, second, unit):
    left_factor, right_factor = factor(first['unit'], unit), factor(second['unit'], unit)
    a, b = first['observations'], second['observations']
    rows = []
    for year in sorted(a.keys() | b.keys()):
        left = a[year] * left_factor if year in a else None
        right = b[year] * right_factor if year in b else None
        difference = right - left if left is not None and right is not None else None
        percent = difference / abs(left) * 100 if difference is not None and left else None
        if any(v is not None and not math.isfinite(v) for v in (left, right, difference, percent)):
            raise ValueError('Comparison exceeds the finite numeric range')
        rows.append(dict(year=int(year), left=left, right=right, difference=difference, percent_change=percent))
    return dict(items=rows, unit=unit, overlap=len(a.keys() & b.keys()),
                left_multiplier=left_factor, right_multiplier=right_factor,
                left_citation=first['citation'], right_citation=second['citation'])


def grid_unit(config, row, rule):
    links = {'CommUnit': ('comm', 'CommId', 'UnitId'), 'StgUnit': ('stg', 'StgId', 'UnitId'),
             'CapUnitId': ('tech', 'TechId', 'CapUnitId'), 'ActUnitId': ('tech', 'TechId', 'ActUnitId'),
             'EmiUnit': ('emis', 'EmisId', 'UnitId')}
    symbols = {'divide': '/', 'multiply': ' ', 'milion': 'million ', 'number': 'count',
               'Currency': config['osy-currency']}
    parts = [element['var'] for element in rule.get('cat', [])]
    if parts == ['percent', 'divide', 'hundert']:
        return 'fraction'
    if not parts:
        raise ValueError('No declared model unit for this parameter. Review and edit it manually')
    for part in parts:
        if part in links:
            group, key, field = links[part]
            symbols[part] = next(item[field] for item in config['osy-' + group] if item[key] == row[key])
    return ' '.join(''.join(symbols[part] for part in parts).split())


def register(api):
    ws = api.workspace

    def stage(kind, details):
        if len(ws.pending) >= 100:
            raise ValueError('Too many pending requests for this revision')
        key = token_hex(12)
        ws.pending[key] = (kind, details, time.monotonic())
        return dict(details, id=key)

    def get(key, kind):
        entry = ws.pending.get(key)
        if not entry or entry[0] != kind:
            raise ValueError('Unknown or stale request. Preview it again')
        return entry[1]

    @api.tool
    def data_sources() -> api.Result:
        """List public series, publisher hosts and units offline. No data is sent."""
        return dict(CATALOG)

    @api.tool
    def search_data_sources(query: str = '', offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Search the offline annual catalog by series, code, publisher or unit. No model or download required."""
        words = query.casefold().split()
        matches = []
        for item in catalog_entries():
            text = ' '.join(item[key] for key in ('series', 'indicator', 'publisher', 'unit', 'host')).casefold()
            if all(word in text for word in words):
                matches.append(item)
        return api.page(matches, offset, limit)

    @api.tool
    def preview_source(series: str, country: str, start: int, end: int) -> api.Result:
        """Build an offline source preview for the open model. Show the publisher, URL, fields and dates to the user."""
        ws.model()
        result = stage('request', plan(series, country, start, end))
        result['request_id'] = result.pop('id')
        return dict(result, expires_in_seconds=600, consent_required=True)

    @api.tool
    def retrieve_data(request_id: str) -> api.Result:
        """After showing preview_source, request desktop consent for one download. Only the user may accept."""
        request = get(request_id, 'request')
        if time.monotonic() - ws.pending.pop(request_id)[2] > 600:
            raise ValueError('Preview expired. No request sent')
        return stage('dataset', retrieve(request))

    @api.tool
    def stage_values(publisher: api.Description, citation: api.Description, unit: str,
                     observations: Annotated[dict[str, FiniteFloat], Field(min_length=1, max_length=250)],
                     uncertainty: api.Description) -> api.Result:
        """Stage user-supplied annual data with attribution and uncertainty. Never downloads a citation."""
        ws.model()
        if not publisher.strip() or not citation.strip() or not 0 < len(unit) <= 32 or not uncertainty.strip():
            raise ValueError('Supply publisher, citation, unit and uncertainty')
        if not all(re.fullmatch('[0-9]{4}', y) for y in observations):
            raise ValueError('Expected four-digit year keys')
        return stage('dataset', dict(publisher=publisher, citation=citation, unit=unit, observations=observations,
                                     uncertainty=uncertainty, supplied_at=now()))

    @api.tool
    def dataset_quality(dataset_id: str, start: int | None = None, end: int | None = None) -> api.Result:
        """Check annual gaps, zeros, negatives, flags and uncertainty in a staged dataset. Defaults to the requested or observed span."""
        return dict(quality(get(dataset_id, 'dataset'), start, end), dataset_id=dataset_id)

    @api.tool
    def compare_datasets(left: str, right: str, target_unit: str | None = None,
                         offset: api.Offset = 0, limit: api.Limit = 100) -> api.Result:
        """Compare two staged dataset IDs by year, right minus left, in the left or target unit. Check definitions before interpreting differences."""
        first, second = get(left, 'dataset'), get(right, 'dataset')
        result = compare(first, second, first['unit'] if target_unit is None else target_unit)
        rows = result.pop('items')
        return dict(result, left=left, right=right, **api.page(rows, offset, limit))

    @api.tool
    def preview_import(dataset_id: str, parameter: str, scenario: str, row: api.Offset,
                       target_unit: str) -> api.Result:
        """Stage a conversion into an annual grid. Review the units, row identity, original and proposed values."""
        dataset = get(dataset_id, 'dataset')
        model = ws.model()
        filename, _, rows = api.grid(model, parameter, scenario)
        current = rows[row]
        params = ws.catalogs['Parameters'][filename.removesuffix('.json')]
        rule = next(p['unitRule'] for p in params if p['id'] == parameter)
        unit = grid_unit(model.config, current, rule)
        if unit != target_unit:
            raise ValueError(f'The model unit for this row is {unit}')
        multiplier = factor(dataset['unit'], target_unit)
        cells = [dict(row=row, column=y, before=current[y], value=v * multiplier)
                 for y, v in dataset['observations'].items() if y in current and y in model.config['osy-years']]
        if not cells or any(not math.isfinite(c['value']) for c in cells):
            raise ValueError('No matching finite model years')
        if parameter in ('CF', 'AF', 'YS', 'SDP') and any(not 0 <= c['value'] <= 1 for c in cells):
            raise ValueError('Expected fractions between zero and one')
        return stage('import', dict(dataset_id=dataset_id, source=dataset, parameter=parameter, scenario=scenario,
                                    dimensions={k:v for k,v in current.items() if k.endswith('Id')},
                                    target_unit=target_unit, multiplier=multiplier, changes=cells))

    @api.tool
    def apply_import(import_id: str, expected_revision: str) -> api.Result:
        """Apply the exact reviewed import, append its provenance to the model and invalidate outputs."""
        details = get(import_id, 'import')
        source = ws.model(expected_revision)
        param = details['parameter']
        file, values, rows = api.grid(source, param, details['scenario'])
        changes = [dict(cell, parameter=param, scenario=details['scenario']) for cell in details['changes']
                   if cell['before'] != cell['value']]
        for cell in changes:
            rows[cell['row']][cell['column']] = cell['value']
        runs = api.affected_runs(source, {param: values}, changes)
        # Applying an identical observation still records its citation.
        with ws.stage(expected_revision, omit_runs=runs, inputs_only=len(runs) == len(source.runs)) as model:
            tables = read(model.path / file)
            tables[param] = values
            write(model.path / file, tables)
            path = model.path / 'provenance.json'
            entries = read(path) if path.exists() else []
            entries.append(dict(details, applied_at=now(), previous_revision=expected_revision))
            write(path, entries)
            model.invalidate_runs(runs)
        return {'updated': len(changes), 'affected_runs': runs, 'source': details['source']}

    @api.tool
    def provenance(offset: api.Offset = 0, limit: api.Limit = 1) -> api.Result:
        """Review source details, uncertainty, conversions and cells from prior imports, newest first."""
        path = ws.model().path / 'provenance.json'
        return api.page(read(path)[::-1] if path.exists() else [], offset, limit)
