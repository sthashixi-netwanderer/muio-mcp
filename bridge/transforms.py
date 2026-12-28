"""Filtered bulk parameter transformations, atomic batch edits, and technology cloning."""
import math
import re
import shutil
from copy import deepcopy
from secrets import token_hex

from intelligence import resolve_parameter
from workspace import LOCAL, Model, desktop_name, grid_files, label, read, write


OPERATIONS = {'set', 'multiply', 'add', 'interpolate', 'compound_growth', 'copy_from',
              'clear_override', 'normalize', 'clamp'}
DIMENSION_ALIASES = {
    'tech': 'TechId', 'technology': 'TechId', 'technologies': 'TechId', 'Tech': 'TechId', 'TechId': 'TechId',
    'comm': 'CommId', 'commodity': 'CommId', 'commodities': 'CommId', 'Comm': 'CommId', 'CommId': 'CommId',
    'emi': 'EmisId', 'emission': 'EmisId', 'emissions': 'EmisId', 'Emi': 'EmisId', 'EmisId': 'EmisId',
    'con': 'ConId', 'constraint': 'ConId', 'constraints': 'ConId', 'Con': 'ConId', 'ConId': 'ConId',
    'stg': 'StgId', 'storage': 'StgId', 'Stg': 'StgId', 'StgId': 'StgId',
    'ts': 'TsId', 'timeslice': 'TsId', 'timeslices': 'TsId', 'Ts': 'TsId', 'TsId': 'TsId',
    'mo': 'MoId', 'mode': 'MoId', 'MoId': 'MoId',
}
ID_TO_CODE = {
    'TechId': ('osy-tech', 'Tech'), 'CommId': ('osy-comm', 'Comm'), 'EmisId': ('osy-emis', 'Emis'),
    'ConId': ('osy-constraints', 'Con'), 'StgId': ('osy-stg', 'Stg'), 'TsId': ('osy-ts', 'Ts'),
}


def finite(value, name='value'):
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f'{name} must be a finite number')
    return float(value)


def resolve_dimension_value(model, key, value):
    section_code = ID_TO_CODE.get(key)
    if not section_code:
        return value
    section, code_key = section_code
    by_code = {str(item.get(code_key)): item.get(code_key + 'Id') for item in model.config.get(section, [])}
    by_id = {str(item.get(code_key + 'Id')): item.get(code_key + 'Id') for item in model.config.get(section, [])}
    return by_code.get(str(value), by_id.get(str(value), value))


def year_selected(spec, column):
    if not column.isdecimal():
        return True
    year = int(column)
    raw = spec.get('_years')
    if raw is None:
        return True
    if isinstance(raw, (int, float)):
        return year == int(raw)
    if isinstance(raw, list):
        return year in {int(item) for item in raw}
    if isinstance(raw, dict):
        if 'gte' in raw and year < raw['gte']:
            return False
        if 'min' in raw and year < raw['min']:
            return False
        if 'from' in raw and year < raw['from']:
            return False
        if 'gt' in raw and year <= raw['gt']:
            return False
        if 'lte' in raw and year > raw['lte']:
            return False
        if 'max' in raw and year > raw['max']:
            return False
        if 'to' in raw and year > raw['to']:
            return False
        if 'lt' in raw and year >= raw['lt']:
            return False
        return True
    raise ValueError('Unsupported year filter')


def prepare_spec(api, model, spec):
    if not isinstance(spec, dict):
        raise ValueError('Each edit must be an object')
    allowed = {'parameter', 'scenario', 'operation', 'value', 'min_value', 'max_value', 'filters', 'columns',
               'source_scenario', 'start_year', 'end_year', 'dry_run'}
    unknown = set(spec) - allowed
    if unknown:
        raise ValueError(f"Unknown edit fields: {', '.join(sorted(unknown))}")
    if not {'parameter', 'scenario', 'operation'} <= set(spec):
        raise ValueError('Each edit needs parameter, scenario, and operation')
    group, entry = resolve_parameter(api, spec['parameter'])
    scenario = spec['scenario']
    if scenario not in model.scenarios:
        raise ValueError(f"Unknown scenario '{scenario}'")
    operation = spec['operation']
    if operation not in OPERATIONS:
        raise ValueError(f"Unknown operation '{operation}'")
    filters = dict(spec.get('filters') or {})
    years = filters.pop('year', filters.pop('years', None))
    if spec.get('start_year') is not None or spec.get('end_year') is not None:
        years = {'gte': spec.get('start_year'), 'lte': spec.get('end_year')}
        years = {key: value for key, value in years.items() if value is not None}
    dimension_filters = {}
    rows_filter = filters.pop('row', None)
    for key, value in filters.items():
        dimension_key = DIMENSION_ALIASES.get(key, key)
        values = value if isinstance(value, list) else [value]
        dimension_filters[dimension_key] = [resolve_dimension_value(model, dimension_key, item) for item in values]
    return {
        'group': group, 'parameter': entry['id'], 'scenario': scenario, 'operation': operation,
        'value': spec.get('value'), 'min_value': spec.get('min_value'), 'max_value': spec.get('max_value'),
        'columns': spec.get('columns'), 'source_scenario': spec.get('source_scenario'),
        'dimension_filters': dimension_filters, 'row_filter': rows_filter, '_years': years,
    }


def row_selected(row, spec, index):
    if spec['row_filter'] is not None and index != spec['row_filter']:
        return False
    return all(row.get(key) in values for key, values in spec['dimension_filters'].items())


def load_tables(api, model, cache, group):
    filename = group + '.json'
    if filename not in cache:
        cache[filename] = read(model.path / filename)
    return filename, cache[filename]


def compute_changes(api, model, cache, spec):
    group, entry = resolve_parameter(api, spec['parameter'])
    parameter = entry['id']
    scenario = spec['scenario']
    operation = spec['operation']
    filename, tables = load_tables(api, model, cache, group)
    if scenario not in tables[parameter]:
        raise ValueError('Scenario is missing from this grid')
    rows = tables[parameter][scenario]
    source_rows = None
    if operation == 'copy_from':
        source = spec.get('source_scenario')
        if not source or source not in tables[parameter]:
            raise ValueError('copy_from needs a valid source_scenario in the same grid')
        source_rows = tables[parameter][source]
        if len(source_rows) != len(rows):
            raise ValueError('Source and target grids have different row counts')

    if operation in ('set', 'multiply', 'add'):
        value = finite(spec.get('value'))
    elif operation == 'compound_growth':
        value = finite(spec.get('value'))
        if value <= -1:
            raise ValueError('compound_growth rate must be greater than -1')
    elif operation == 'normalize':
        value = finite(spec.get('value', 1))
    elif operation == 'clamp':
        if spec.get('min_value') is None and spec.get('max_value') is None:
            raise ValueError('clamp needs min_value and/or max_value')
        if spec.get('min_value') is not None:
            finite(spec['min_value'], 'min_value')
        if spec.get('max_value') is not None:
            finite(spec['max_value'], 'max_value')
        if spec.get('min_value') is not None and spec.get('max_value') is not None and spec['min_value'] > spec['max_value']:
            raise ValueError('clamp min_value exceeds max_value')
    elif operation == 'clear_override' and scenario == 'SC_0':
        raise ValueError('clear_override cannot clear the base scenario')

    selected_rows = [index for index, row in enumerate(rows) if row_selected(row, spec, index)]
    proposed = {}

    def columns_for(index):
        editable = api.editable(rows[index])
        requested = spec.get('columns') or editable
        if set(requested) - set(editable):
            raise ValueError('Unknown or non-numerical column')
        return [column for column in requested if year_selected(spec, column)]

    if operation == 'normalize':
        by_column = {}
        for index in selected_rows:
            for column in columns_for(index):
                by_column.setdefault(column, []).append(index)
        for column, indexes in by_column.items():
            total = sum(rows[index].get(column) or 0 for index in indexes)
            if not math.isfinite(total) or abs(total) < 1e-15:
                raise ValueError('Cannot normalize a selection whose values sum to zero')
            for index in indexes:
                proposed[(index, column)] = (rows[index].get(column) or 0) / total * value
    elif operation == 'interpolate':
        for index in selected_rows:
            year_columns = sorted([column for column in columns_for(index) if column.isdecimal()], key=int)
            known = [(int(column), rows[index].get(column)) for column in year_columns
                     if isinstance(rows[index].get(column), (int, float))]
            if len(known) < 2:
                raise ValueError('interpolate needs at least two known values in a selected row')
            for column in year_columns:
                if rows[index].get(column) is not None:
                    continue
                year = int(column)
                before = max((point for point in known if point[0] < year), default=None)
                after = min((point for point in known if point[0] > year), default=None)
                if before and after:
                    proposed[(index, column)] = before[1] + (after[1] - before[1]) * (year - before[0]) / (after[0] - before[0])
    elif operation == 'compound_growth':
        for index in selected_rows:
            year_columns = sorted([column for column in columns_for(index) if column.isdecimal()], key=int)
            for offset, column in enumerate(year_columns):
                old = rows[index].get(column)
                if isinstance(old, (int, float)):
                    proposed[(index, column)] = old * (1 + value) ** offset
    else:
        for index in selected_rows:
            for column in columns_for(index):
                old = rows[index].get(column)
                if operation == 'set':
                    new = value
                elif operation == 'multiply':
                    new = None if old is None else old * value
                elif operation == 'add':
                    new = None if old is None else old + value
                elif operation == 'clamp':
                    if old is None:
                        continue
                    new = old
                    if spec.get('min_value') is not None:
                        new = max(new, spec['min_value'])
                    if spec.get('max_value') is not None:
                        new = min(new, spec['max_value'])
                elif operation == 'copy_from':
                    new = source_rows[index].get(column)
                elif operation == 'clear_override':
                    new = None
                else:  # defensive; OPERATIONS checked in prepare_spec
                    raise ValueError('Unknown operation')
                proposed[(index, column)] = new

    changes = []
    for (index, column), new in sorted(proposed.items(), key=lambda item: (item[0][0], str(item[0][1]))):
        old = rows[index].get(column)
        if old == new:
            continue
        if scenario == 'SC_0' and new is None:
            raise ValueError('The base scenario needs a number')
        if new is not None and (isinstance(new, bool) or not isinstance(new, (int, float)) or not math.isfinite(new)):
            raise ValueError('Transformation produced a non-finite value')
        changes.append({
            'parameter': parameter, 'scenario': scenario, 'row': index, 'column': column,
            'dimensions': {key: value for key, value in rows[index].items() if key.endswith('Id')},
            'before': old, 'after': new,
        })
        rows[index][column] = new
    return changes


def affected_runs(model, tables, changes):
    """Compare inherited values before and after the entire transaction."""
    before = {(c['parameter'], c['row'], c['column'], c['scenario']): c['before'] for c in changes}
    cells = {key[:3] for key in before}
    affected = []
    for run, info in model.runs.items():
        order = [s['ScenarioId'] for s in info['Scenarios'] if s['Active']]
        for param, row, col in cells:
            old = new = None
            for sid in order:
                value = tables[param][sid][row][col]
                original = before.get((param, row, col, sid), value)
                if original is not None:
                    old = original
                if value is not None:
                    new = value
            if old != new:
                affected.append(run)
                break
    return affected


def plan_specs(api, model, specs):
    cache = {}
    net = {}
    locations = {}
    for raw_spec in specs:
        spec = prepare_spec(api, model, raw_spec)
        locations[spec['parameter']] = spec['group'] + '.json'
        for change in compute_changes(api, model, cache, spec):
            key = tuple(change[k] for k in ('parameter', 'scenario', 'row', 'column'))
            net.setdefault(key, change)['after'] = change['after']
    changes = [c for c in net.values() if c['before'] != c['after']]
    files = {locations[c['parameter']]: cache[locations[c['parameter']]] for c in changes}
    tables = {p: table for file in files.values() for p, table in file.items()}
    return changes, affected_runs(model, tables, changes), files


def save_changes(model, runs, files):
    for filename, tables in files.items():
        write(model.path / filename, tables)
    model.invalidate_runs(runs)


def apply_specs(api, model, specs):
    changes, runs, files = plan_specs(api, model, specs)
    save_changes(model, runs, files)
    return changes


def register(api):
    ws = api.workspace

    def transform(specs, expected_revision, dry_run):
        source = ws.model(expected_revision)
        changes, runs, files = plan_specs(api, source, specs)
        if changes and not dry_run:
            with ws.stage(expected_revision, inputs_only=len(runs) == len(source.runs), omit_runs=runs) as model:
                save_changes(model, runs, files)
        return {'dry_run': dry_run, 'affected': len(changes), 'updated': 0 if dry_run else len(changes),
                'changes': changes[:25], 'preview_truncated': len(changes) > 25,
                'changed': bool(changes) and not dry_run, 'affected_runs': runs,
                'invalidates_outputs': bool(runs) and not dry_run}

    @api.tool
    def transform_parameter(parameter: str, scenario: str, expected_revision: str, operation: str,
                            value: float | None = None, filters: dict | None = None, columns: list[str] | None = None,
                            source_scenario: str | None = None, min_value: float | None = None,
                            max_value: float | None = None, start_year: int | None = None, end_year: int | None = None,
                            dry_run: bool = False) -> api.Result:
        """Preview or apply one filtered bulk transformation. Unknown or invalid edits roll back; dry_run changes nothing."""
        spec = {'parameter': parameter, 'scenario': scenario, 'operation': operation, 'value': value,
                'filters': filters or {}, 'columns': columns, 'source_scenario': source_scenario,
                'min_value': min_value, 'max_value': max_value, 'start_year': start_year, 'end_year': end_year}
        return transform([spec], expected_revision, dry_run)

    @api.tool
    def batch_edit(edits: list[dict], expected_revision: str, dry_run: bool = False) -> api.Result:
        """Apply several parameter transformations atomically across grids, or preview them with dry_run=true."""
        if not edits or len(edits) > 100:
            raise ValueError('Supply between 1 and 100 edits')
        return transform(edits, expected_revision, dry_run)

    @api.tool
    def clone_technology(technology: str, expected_revision: str, code: str | None = None,
                         description: str = '') -> api.Result:
        """Clone a technology, its links, and its TechId-bearing parameter values under a new code and ID."""
        from authoring import rebuild, require
        with ws.stage(expected_revision, inputs_only=True) as model:
            source = require(model.config, 'tech', 'Tech', technology)
            entries = model.config['osy-tech']
            new_code = code or source['Tech']
            if code is None:
                suffix = 2
                while any(row['Tech'] == new_code for row in entries):
                    new_code = f"{source['Tech']}_{suffix}"
                    suffix += 1
            if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,47}', new_code):
                raise ValueError('Use a valid technology code')
            if any(row['Tech'] == new_code for row in entries):
                raise ValueError('Duplicate technology code')
            identifier = 'TEC_' + token_hex(5)
            clone = deepcopy(source)
            clone.update({'Tech': new_code, 'TechId': identifier, 'Desc': description or source.get('Desc', '')})
            entries.append(clone)
            rebuild(model)
            copied = 0
            for path in grid_files(model.path):
                tables = read(path)
                changed = False
                for scenarios in tables.values():
                    for rows in scenarios.values():
                        old_rows = [row for row in rows if row.get('TechId') == source['TechId']]
                        if not old_rows:
                            continue
                        index = {tuple(sorted((k, v) for k, v in row.items() if k.endswith('Id') and k != 'TechId')): row
                                 for row in old_rows}
                        for row in rows:
                            if row.get('TechId') != identifier:
                                continue
                            match = index.get(tuple(sorted((k, v) for k, v in row.items() if k.endswith('Id') and k != 'TechId')))
                            if match:
                                for key in row:
                                    if not key.endswith('Id') and key in match:
                                        row[key] = deepcopy(match[key])
                                copied += 1
                                changed = True
                if changed:
                    write(path, tables)
            model.invalidate()
        return {'id': identifier, 'code': new_code, 'source': source['TechId'], 'source_code': source['Tech'],
                'values_copied_rows': copied}
