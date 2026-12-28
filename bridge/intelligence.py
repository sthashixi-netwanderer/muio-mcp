"""Model inspection, discovery, effective values, and scenario/run diffs."""
import difflib
import re
from collections import Counter, defaultdict

from analysis_tools import active
from bridge_platform import BridgeError
from sources import grid_unit
from workspace import read


DIMENSION_NAMES = {
    'r': 'region', 't': 'technology', 'y': 'year', 'm': 'mode', 'f': 'commodity',
    'e': 'emission', 's': 'storage', 'cn': 'constraint', 'l': 'timeslice',
    'se': 'season', 'dt': 'day_type', 'dtb': 'day_type_bracket',
}
ENTITY_SECTIONS = {
    'technologies': ('osy-tech', 'Tech'),
    'commodities': ('osy-comm', 'Comm'),
    'emissions': ('osy-emis', 'Emis'),
    'storage': ('osy-stg', 'Stg'),
    'constraints': ('osy-constraints', 'Con'),
    'scenarios': ('osy-scenarios', 'Scenario'),
    'timeslices': ('osy-ts', 'Ts'),
    'tech_groups': ('osy-techGroups', 'TechGroup'),
}


def normalize(text):
    return re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9]+', ' ', str(text).lower())).strip()


def tokens(text):
    return [token for token in normalize(text).split() if token]


def score_match(query, values):
    needle = normalize(query)
    if not needle:
        return 0
    best = 0
    query_tokens = set(tokens(query))
    for value in values:
        if value is None:
            continue
        text = normalize(value)
        if not text:
            continue
        if text == needle:
            best = max(best, 100)
        elif text.startswith(needle):
            best = max(best, 85)
        elif needle in text:
            best = max(best, 70)
        elif query_tokens and query_tokens <= set(text.split()):
            best = max(best, 65)
        elif query_tokens & set(text.split()):
            best = max(best, 35)
        best = max(best, int(difflib.SequenceMatcher(None, needle, text).ratio() * 40))
    return best


def unit_template(rule):
    parts = [element.get('var') for element in rule.get('cat', []) if element.get('var')]
    if parts == ['percent', 'divide', 'hundert']:
        return 'fraction'
    if not parts:
        return 'dimensionless'
    symbols = {'divide': '/', 'multiply': ' ', 'milion': 'million ', 'number': 'count',
               'thousand': 'thousand ', 'years': 'year'}
    return ' '.join(''.join(symbols.get(part, part) for part in parts).split())


def parameter_catalog(api):
    rows = []
    for group, entries in api.workspace.catalogs['Parameters'].items():
        for entry in entries:
            rows.append((group, entry))
    return rows


def resolve_parameter(api, query):
    wanted = str(query)
    exact = []
    normalized = normalize(wanted)
    for group, entry in parameter_catalog(api):
        candidates = [entry.get('id'), entry.get('name'), entry.get('value')]
        if wanted in candidates or wanted.lower() == str(entry.get('id', '')).lower():
            exact.append((group, entry))
        elif normalized and normalized in {normalize(candidate) for candidate in candidates if candidate}:
            exact.append((group, entry))
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise ValueError('Ambiguous parameter. Use the exact internal ID')
    ranked = sorted(parameter_catalog(api),
                    key=lambda item: score_match(wanted, [item[1].get('id'), item[1].get('name'), item[1].get('value')]),
                    reverse=True)
    suggestions = [entry['id'] for _, entry in ranked[:3] if score_match(wanted, [entry.get('id'), entry.get('name'), entry.get('value')]) > 0]
    raise BridgeError(f"Unknown parameter '{wanted}'. Use search_parameters first", code='UNKNOWN_PARAMETER',
                      suggestions=suggestions, recommended_tool='search_parameters')


def searchable_parameters(api, query, catalog='Parameters', group=None):
    rows = []
    for key, entries in api.workspace.catalogs[catalog].items():
        if group is not None and key != group:
            continue
        for entry in entries:
            score = score_match(query, [entry.get('id'), entry.get('name'), entry.get('value')])
            if score:
                rows.append((score, key, entry))
    return sorted(rows, key=lambda row: (-row[0], row[2].get('id', '')))


def dimensions_of(row):
    return {key: value for key, value in row.items() if key.endswith('Id')}


def normalize_filters(model, filters):
    if not filters:
        return {}
    config = model.config
    maps = {}
    for section, key in [('osy-tech', 'Tech'), ('osy-comm', 'Comm'), ('osy-emis', 'Emis'),
                         ('osy-stg', 'Stg'), ('osy-constraints', 'Con'), ('osy-ts', 'Ts'), ('osy-scenarios', 'Scenario')]:
        maps[key] = {str(item.get(key)): item.get(key + 'Id') for item in config.get(section, [])}
        maps[key + 'Id'] = {str(item.get(key)): item.get(key + 'Id') for item in config.get(section, [])}
    result = {}
    for key, value in filters.items():
        lookup = key if key in maps else key[:-2] if key.endswith('Id') else key
        result[key if key.endswith('Id') or key == 'MoId' else key + 'Id' if lookup in maps else key] = maps.get(lookup, {}).get(str(value), value)
    return result


def row_matches(row, filters):
    return all(row.get(key) == value for key, value in filters.items())


def effective_cells(api, model, run, parameter, row=None, column=None, filters=None):
    group, entry = resolve_parameter(api, parameter)
    parameter_id = entry['id']
    order = active(model, run)
    if not order:
        raise ValueError('Run has no active scenarios')
    grids = {}
    for scenario in order:
        _, _, rows = api.grid(model, parameter_id, scenario)
        grids[scenario] = rows
    base_rows = grids[order[0]]
    wanted_filters = normalize_filters(model, filters)
    cells = []
    row_indexes = [row] if row is not None else range(len(base_rows))
    for index in row_indexes:
        if index is None or index < 0 or index >= len(base_rows):
            raise ValueError('Invalid row. Read the raw parameter grid first')
        base = base_rows[index]
        if not row_matches(base, wanted_filters):
            continue
        columns = [column] if column is not None else api.editable(base)
        for col in columns:
            if col not in api.editable(base):
                raise ValueError('Invalid column for this parameter')
            chain = []
            supplied_by = None
            value = None
            for scenario in order:
                scenario_value = grids[scenario][index].get(col)
                chain.append({'scenario': scenario, 'value': scenario_value})
                if scenario_value is not None:
                    supplied_by = scenario
                    value = scenario_value
            status = 'missing' if supplied_by is None else 'base' if supplied_by == order[0] else 'overridden'
            cells.append({
                'row': index, 'column': col, 'dimensions': dimensions_of(base),
                'value': value, 'effective_value': value, 'supplied_by': supplied_by,
                'status': status, 'chain': chain,
            })
    return group, entry, cells


def register(api):
    ws = api.workspace

    @api.tool
    def inspect_model(detail: str = 'summary') -> api.Result:
        """Return a compact model overview, or standard/full detail with sets, runs, and data-quality checks."""
        if detail not in ('summary', 'standard', 'full'):
            raise ValueError("Use detail='summary', 'standard', or 'full'")
        model = ws.model()
        config = model.config
        years = [int(y) for y in config.get('osy-years', [])]
        technologies = config.get('osy-tech', [])
        commodities = config.get('osy-comm', [])
        linked_commodities = {target for tech in technologies for target in tech.get('IAR', []) + tech.get('OAR', [])}
        result = {
            'name': config.get('osy-casename'),
            'study_id': model.study_id,
            'description': config.get('osy-desc', ''),
            'version': str(config.get('osy-version', '')),
            'currency': config.get('osy-currency'),
            'revision': ws.revision,
            'horizon': [min(years), max(years)] if years else [],
            'years': years,
            'counts': {
                'technologies': len(technologies),
                'commodities': len(commodities),
                'emissions': len(config.get('osy-emis', [])),
                'storage': len(config.get('osy-stg', [])),
                'constraints': len(config.get('osy-constraints', [])),
                'scenarios': len(config.get('osy-scenarios', [])),
                'timeslices': len(config.get('osy-ts', [])),
                'years': len(years),
                'modes': int(config.get('osy-mo', 1) or 1),
                'tech_groups': len(config.get('osy-techGroups', [])),
            },
            'technologies': [item.get('Tech') for item in technologies],
            'commodities': [item.get('Comm') for item in commodities],
            'emissions': [item.get('Emis') for item in config.get('osy-emis', [])],
            'storage': [item.get('Stg') for item in config.get('osy-stg', [])],
            'timeslices': [item.get('Ts') for item in config.get('osy-ts', [])],
            'scenarios': [item.get('ScenarioId') for item in config.get('osy-scenarios', [])],
            'runs': list(model.runs.keys()),
            'validation': {'last_status': 'unknown', 'tool': 'validate', 'diagnostics_tool': 'diagnose'},
            'data_quality': {
                'technologies_without_links': [t.get('Tech') for t in technologies if not t.get('IAR') and not t.get('OAR')],
                'commodities_without_links': [c.get('CommId') for c in commodities if c.get('CommId') not in linked_commodities],
                'commodities_without_unit': [c.get('Comm') for c in commodities if not c.get('UnitId')],
            },
        }
        if detail in ('standard', 'full'):
            result['properties'] = {key: value for key, value in config.items() if not isinstance(value, list)}
            result['scenario_details'] = config.get('osy-scenarios', [])
            result['run_details'] = []
            for run, data in model.runs.items():
                result['run_details'].append({
                    'run': run, 'description': data.get('Desc', ''),
                    'active': [s['ScenarioId'] for s in data.get('Scenarios', []) if s.get('Active')],
                    'has_data': (model.run_path(run) / 'data.txt').is_file(),
                    'has_report': (model.run_path(run) / 'results.txt').is_file(),
                    'runtime': data.get('Runtime', ''),
                })
        if detail == 'full':
            result['sets'] = {key: value for key, value in config.items() if isinstance(value, list)}
        return result

    @api.tool
    def search_parameters(query: str, catalog: str = 'Parameters', group: str | None = None,
                          offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Search parameter/variable/dual/indicator metadata by ID, name, or description words."""
        if catalog not in ws.catalogs:
            raise ValueError('Unknown catalog')
        rows = []
        for score, key, entry in searchable_parameters(api, query, catalog, group):
            rows.append({
                'id': entry.get('id'), 'name': entry.get('name'), 'value': entry.get('value'),
                'group': key, 'default': entry.get('default'), 'dimensions': entry.get('setrelation', []),
                'dimension_names': [DIMENSION_NAMES.get(item, item) for item in entry.get('setrelation', [])],
                'unit': unit_template(entry.get('unitRule') or {}), 'score': score,
            })
        return api.page(rows, offset, limit)

    @api.tool
    def search_entities(query: str, kinds: list[str] | None = None,
                        offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Search technologies, commodities, emissions, storage, constraints, scenarios, and timeslices."""
        model = ws.model()
        wanted = kinds or list(ENTITY_SECTIONS)
        unknown = set(wanted) - set(ENTITY_SECTIONS)
        if unknown:
            raise ValueError(f"Unknown entity kinds: {', '.join(sorted(unknown))}")
        rows = []
        for kind in wanted:
            section, key = ENTITY_SECTIONS[kind]
            for item in model.config.get(section, []):
                code = item.get(key)
                identifier = item.get(key + 'Id')
                values = [identifier, code, item.get('Desc'), item.get('UnitId'), item.get('CapUnitId'), item.get('ActUnitId')]
                score = score_match(query, values)
                if not score:
                    continue
                row = {'kind': kind, 'id': identifier, 'code': code, 'name': code,
                       'description': item.get('Desc', ''), 'score': score}
                if kind == 'technologies':
                    row.update({'capacity_unit': item.get('CapUnitId'), 'activity_unit': item.get('ActUnitId'),
                                'inputs': item.get('IAR', []), 'outputs': item.get('OAR', []), 'emissions': item.get('EAR', [])})
                elif kind == 'commodities':
                    row.update({'unit': item.get('UnitId'), 'balance_level': item.get('BalanceLevel')})
                elif kind == 'emissions':
                    row.update({'unit': item.get('UnitId')})
                elif kind == 'storage':
                    row.update({'unit': item.get('UnitId'), 'operation': item.get('Operation'),
                                'charge_technology': item.get('TTS'), 'discharge_technology': item.get('TFS')})
                elif kind == 'constraints':
                    row.update({'tag': item.get('Tag'), 'member_count': len(item.get('CM', []))})
                elif kind == 'timeslices':
                    row.update({'season': item.get('SE'), 'day_type': item.get('DT'), 'day_type_bracket': item.get('DTB')})
                rows.append(row)
        return api.page(sorted(rows, key=lambda row: (-row['score'], row['kind'], str(row['code']))), offset, limit)

    @api.tool
    def describe_parameter(parameter: str, run: str | None = None) -> api.Result:
        """Describe one parameter by exact ID or exact catalog name, including units, examples, and related IDs."""
        model = ws.model()
        group, entry = resolve_parameter(api, parameter)
        parameter_id = entry['id']
        _, _, rows = api.grid(model, parameter_id, 'SC_0')
        columns = api.editable(rows[0]) if rows else []
        values = [row[col] for row in rows for col in columns if isinstance(row.get(col), (int, float))]
        try:
            unit = grid_unit(model.config, rows[0], entry.get('unitRule') or {}) if rows else unit_template(entry.get('unitRule') or {})
        except Exception:
            unit = unit_template(entry.get('unitRule') or {})
        related = []
        tokenset = set(tokens(entry.get('name')) + tokens(entry.get('value')))
        for other_group, other in parameter_catalog(api):
            if other['id'] == parameter_id:
                continue
            overlap = tokenset & set(tokens(other.get('name')) + tokens(other.get('value')))
            if other_group == group or overlap or other.get('setrelation') == entry.get('setrelation'):
                related.append(other['id'])
        applicable = {}
        for relation in entry.get('setrelation', []):
            name = DIMENSION_NAMES.get(relation, relation)
            counts = Counter()
            for row in rows:
                for key, value in dimensions_of(row).items():
                    counts[key] += 1
            applicable[name] = {'rows': len(rows)}
        if run:
            _, _, cells = effective_cells(api, model, run, parameter_id)
            applicable['run'] = run
            applicable['missing_cells'] = sum(cell['value'] is None for cell in cells)
            applicable['overridden_cells'] = sum(cell['status'] == 'overridden' for cell in cells)
        return {
            'id': parameter_id, 'name': entry.get('name'), 'value': entry.get('value'), 'group': group,
            'default': entry.get('default'), 'dimensions': entry.get('setrelation', []),
            'dimension_names': [DIMENSION_NAMES.get(item, item) for item in entry.get('setrelation', [])],
            'unit': unit, 'unit_rule': entry.get('unitRule', {}), 'row_count': len(rows),
            'populated_cells': len(values), 'nonzero_cells': sum(value != 0 for value in values),
            'columns': columns, 'example_values': list(dict.fromkeys(values))[:5],
            'scenarios': list(model.scenarios.keys()), 'applicable': applicable,
            'related_parameters': related[:25],
        }

    @api.tool
    def effective_parameter(run: str, parameter: str, row: int | None = None, column: str | None = None,
                            filters: dict[str, str | int] | None = None, include_provenance: bool = True,
                            offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Resolve values actually used by a run after scenario inheritance, optionally showing the supplying chain."""
        model = ws.model()
        _, entry, cells = effective_cells(api, model, run, parameter, row, column, filters)
        if not include_provenance:
            cells = [{key: value for key, value in cell.items() if key != 'chain'} for cell in cells]
        result = api.page(cells, offset, limit)
        result.update({'run': run, 'parameter': entry['id']})
        return result

    @api.tool
    def explain_override(run: str, parameter: str, row: int, column: str) -> api.Result:
        """Explain one effective cell: every active scenario value, the supplier, and whether it was overridden."""
        model = ws.model()
        _, entry, cells = effective_cells(api, model, run, parameter, row, column)
        if len(cells) != 1:
            raise ValueError('Cell not found')
        cell = cells[0]
        return {
            'run': run, 'parameter': entry['id'], 'row': row, 'column': column,
            'dimensions': cell['dimensions'], 'effective_value': cell['value'],
            'supplied_by': cell['supplied_by'], 'status': cell['status'], 'chain': cell['chain'],
        }

    @api.tool
    def diff_scenarios(left: str, right: str, parameter: str, row: int | None = None, column: str | None = None,
                       filters: dict[str, str | int] | None = None,
                       offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Compare raw cells in two scenarios, aligned by row and column."""
        model = ws.model()
        _, entry = resolve_parameter(api, parameter)
        parameter_id = entry['id']
        if left not in model.scenarios or right not in model.scenarios:
            raise ValueError('Unknown scenario. Use configuration section osy-scenarios')
        _, _, left_rows = api.grid(model, parameter_id, left)
        _, _, right_rows = api.grid(model, parameter_id, right)
        if len(left_rows) != len(right_rows):
            raise ValueError('Scenario grids have different row counts')
        wanted = normalize_filters(model, filters)
        rows = []
        indexes = [row] if row is not None else range(len(left_rows))
        for index in indexes:
            if index < 0 or index >= len(left_rows):
                raise ValueError('Invalid row')
            if not row_matches(left_rows[index], wanted):
                continue
            columns = [column] if column is not None else api.editable(left_rows[index])
            for col in columns:
                a, b = left_rows[index].get(col), right_rows[index].get(col)
                if a != b:
                    rows.append({'row': index, 'column': col, 'dimensions': dimensions_of(left_rows[index]),
                                 'left': a, 'right': b, 'delta': None if a is None or b is None else b - a})
        result = api.page(rows, offset, limit)
        result.update({'left': left, 'right': right, 'parameter': parameter_id})
        return result

    @api.tool
    def diff_runs(left: str, right: str, parameter: str, row: int | None = None, column: str | None = None,
                  filters: dict[str, str | int] | None = None,
                  offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Compare effective values used by two runs after scenario inheritance."""
        model = ws.model()
        _, entry, left_cells = effective_cells(api, model, left, parameter, row, column, filters)
        _, _, right_cells = effective_cells(api, model, right, parameter, row, column, filters)
        right_map = {(cell['row'], cell['column']): cell for cell in right_cells}
        rows = []
        for cell in left_cells:
            other = right_map.get((cell['row'], cell['column']))
            if other is None or cell['value'] == other['value']:
                continue
            rows.append({
                'row': cell['row'], 'column': cell['column'], 'dimensions': cell['dimensions'],
                'left': cell['value'], 'right': other['value'],
                'delta': None if cell['value'] is None or other['value'] is None else other['value'] - cell['value'],
                'left_supplied_by': cell['supplied_by'], 'right_supplied_by': other['supplied_by'],
            })
        result = api.page(rows, offset, limit)
        result.update({'left_run': left, 'right_run': right, 'parameter': entry['id']})
        return result
