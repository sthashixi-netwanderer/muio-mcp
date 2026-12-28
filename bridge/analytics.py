"""Deterministic results querying and MUIO energy analytics.

Formulas use saved MUIO pivots and explicit classifications. Values are grouped
by declared model units; incompatible capacity/activity classes are never summed
into a single share.
"""
import math
import statistics
from collections import defaultdict

OBJECTIVE_ASSUMPTIONS = [
    'OV is the full-horizon objective in millions of model currency. Year and dimension filters do not apply.'
]


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def get_rows(model, run, variable):
    # Never fall back on an ambiguous, stale or malformed table.
    if (run, variable) not in model.result_index():
        variable = variable[:-2] if variable.endswith('_y') else variable + '_y'
    return model.result(run, variable)


def dims_of(row):
    return {key: value for key, value in row.items() if not key.isdecimal() and key != 'ObjectiveValue'}


def entity_maps(model):
    maps = {}
    for section, key in [('osy-tech', 'Tech'), ('osy-comm', 'Comm'), ('osy-emis', 'Emis'), ('osy-stg', 'Stg'),
                         ('osy-constraints', 'Con'), ('osy-ts', 'Ts')]:
        by_id = {}
        by_code = {}
        for item in model.config.get(section, []):
            by_id[item[key + 'Id']] = item
            by_code[item[key]] = item
        maps[section] = (by_id, by_code, key)
    return maps


def resolve_entity(model, section, key, value, label):
    by_id, by_code, _ = entity_maps(model)[section]
    item = by_id.get(str(value)) or by_code.get(str(value))
    if item is None:
        raise ValueError(f'Unknown {label} {value!r}. Use search_entities first')
    return item


def resolve_technologies(model, values):
    result = []
    seen = set()
    for value in values or []:
        item = resolve_entity(model, 'osy-tech', 'Tech', value, 'technology')
        if item['TechId'] not in seen:
            seen.add(item['TechId'])
            result.append(item)
    return result


def resolve_commodity(model, value):
    return resolve_entity(model, 'osy-comm', 'Comm', value, 'commodity') if value else None


def resolve_emission(model, value):
    return resolve_entity(model, 'osy-emis', 'Emis', value, 'emission')


def selected_years(model, year=None, years=None):
    available = [int(item) for item in model.config.get('osy-years', [])]
    selected = [int(item) for item in years] if years else [int(year)] if year is not None else available
    if not selected or set(selected) - set(available):
        raise ValueError('Choose years inside the model horizon')
    return selected


def normalize_dimension_name(name):
    aliases = {
        'TechId': 'Tech', 'technology': 'Tech', 'technologies': 'Tech', 'tech': 'Tech',
        'CommId': 'Comm', 'commodity': 'Comm', 'commodities': 'Comm', 'comm': 'Comm',
        'EmisId': 'Emi', 'emission': 'Emi', 'emissions': 'Emi', 'emi': 'Emi',
        'TsId': 'Ts', 'timeslice': 'Ts', 'timeslices': 'Ts', 'ts': 'Ts',
        'MoId': 'MoId', 'mode': 'MoId', 'modes': 'MoId',
        'StgId': 'Stg', 'storage': 'Stg', 'stg': 'Stg',
        'ConId': 'Con', 'constraint': 'Con', 'constraints': 'Con', 'con': 'Con',
    }
    return aliases.get(name, name)


def normalize_filter_value(model, dimension, value, maps=None):
    section_by_dimension = {
        'Tech': ('osy-tech', 'Tech'), 'Comm': ('osy-comm', 'Comm'), 'Emi': ('osy-emis', 'Emis'),
        'Stg': ('osy-stg', 'Stg'), 'Con': ('osy-constraints', 'Con'), 'Ts': ('osy-ts', 'Ts'),
    }
    if dimension not in section_by_dimension:
        return value
    section, key = section_by_dimension[dimension]
    by_id, by_code, _ = (maps or entity_maps(model))[section]
    item = by_id.get(str(value)) or by_code.get(str(value))
    if item is None:
        return value
    return item[key]


def normalize_filters(model, filters):
    result = {}
    maps = entity_maps(model) if filters else None
    for key, value in (filters or {}).items():
        dimension = normalize_dimension_name(key)
        values = value if isinstance(value, list) else [value]
        codes = {str(normalize_filter_value(model, dimension, item, maps)) for item in values}
        if dimension in result and codes != result[dimension]:
            raise ValueError(f'Conflicting filters for {dimension}')
        result[dimension] = codes
    return result


def result_unit(model, maps, variable, dims):
    """Resolve variable units from the original dimensions, before grouping drops them."""
    variable = (variable or '').removesuffix('_y')
    if variable in ('OV', 'AIC', 'AFOC', 'AVOC', 'TEP', 'SV', 'CI', 'SVS', 'CIS'):
        return f"million {model.config.get('osy-currency') or 'model currency'}"
    if variable in ('ANC', 'NC', 'TCA'):
        section, dimension, field = 'osy-tech', 'Tech', 'CapUnitId'
    elif variable in ('TATABM', 'ROA', 'TTMPA'):
        section, dimension, field = 'osy-tech', 'Tech', 'ActUnitId'
    elif variable in ('NSC', 'ANSC', 'TSC'):
        section, dimension, field = 'osy-stg', 'Stg', 'UnitId'
    elif variable in ('ATE', 'ATEBM', 'EBAC', 'AEL_d'):
        section, dimension, field = 'osy-emis', 'Emi', 'UnitId'
    elif variable in ('PBT', 'UBT', 'ITNC', 'ITTC', 'D', 'ROPBT', 'ROUBT',
                      'EB_d', 'EBA_d', 'EBTs_d', 'EBSe_d'):
        section, dimension, field = 'osy-comm', 'Comm', 'UnitId'
    elif variable in ('NONTU', 'UDCI_d', 'UDCE_d'):
        return 'number'
    else:
        return None
    code = dims.get(dimension)
    unit = maps[section][1].get(code, {}).get(field)
    if not unit:
        raise ValueError(f'Missing unit for {variable} {dimension}={code}. Check model configuration')
    if variable.endswith('_d'):
        return f"million {model.config.get('osy-currency') or 'model currency'}/{unit}"
    return f'{unit}/year' if variable in ('ROA', 'ROPBT', 'ROUBT') else unit


def check_units(previous, current):
    if previous != current:
        raise ValueError('Incompatible units or emission inventories. Filter or group by Tech, Comm, Emi or Stg')


def aggregate_rows(model, rows, years, group_by, filters, aggregation='sum', weight_rows=None,
                   weight_variable=None, *, variable=None, require_unique=False):
    if variable == 'OV':
        group_by, filters, years = (), None, ('ObjectiveValue',)
    wanted_filters = normalize_filters(model, filters)
    year_set = {str(year) for year in years}
    maps = entity_maps(model)
    units = {}
    seen = set()
    weight_map = {}
    if weight_rows is not None:
        for row in weight_rows:
            dims = dims_of(row)
            for column in year_set:
                if column in row:
                    weight_map[(tuple(sorted(dims.items())), column)] = row[column]
    grouped = {}
    if group_by is None:
        groups = {name for row in rows for name in dims_of(row)}
    else:
        groups = {normalize_dimension_name(name) for name in group_by}
    for row in rows:
        dims = dims_of(row)
        if any(str(dims.get(key)) not in values for key, values in wanted_filters.items()):
            continue
        columns = year_set.intersection(row)
        if not columns:
            continue
        group = tuple(sorted((name, dims.get(name)) for name in groups))
        unit = result_unit(model, maps, variable, dims)
        weight_unit = result_unit(model, maps, weight_variable, dims) if aggregation == 'weighted_mean' else None
        # CO2 and CO2-equivalent can have identical units but overlapping inventories.
        signature = (unit, dims.get('Emi'), weight_unit)
        check_units(units.setdefault(group, signature), signature)
        for column in columns:
            if require_unique:
                identity = (tuple(sorted(dims.items())), column)
                if identity in seen:
                    raise ValueError('Ambiguous pivot row. Inspect the raw result table')
                seen.add(identity)
            key = (group, column)
            bucket = grouped.setdefault(key, {'values': [], 'weights': [], 'missing': 0, 'count': 0})
            bucket['count'] += 1
            value = row[column]
            if is_number(value):
                if aggregation == 'weighted_mean':
                    weight = weight_map.get((tuple(sorted(dims.items())), column))
                    if is_number(weight):
                        bucket['values'].append(value)
                        bucket['weights'].append(weight)
                    else:
                        bucket['missing'] += 1
                else:
                    bucket['values'].append(value)
            else:
                bucket['missing'] += 1
    result = []
    for (group_key, column), bucket in sorted(grouped.items(), key=lambda item: (str(item[0][0]), item[0][1])):
        values = bucket['values']
        if not values:
            value = None
        elif aggregation == 'sum':
            value = sum(values)
        elif aggregation == 'mean':
            value = statistics.mean(values)
        elif aggregation == 'min':
            value = min(values)
        elif aggregation == 'max':
            value = max(values)
        elif aggregation == 'single':
            if len(values) != 1:
                raise ValueError('aggregation=single requires exactly one numeric value per group/year')
            value = values[0]
        elif aggregation == 'weighted_mean':
            total_weight = sum(bucket['weights'])
            value = sum(item * weight for item, weight in zip(values, bucket['weights'])) / total_weight if total_weight else None
        else:
            raise ValueError('Unknown aggregation')
        unit, emission, _ = units[group_key]
        row = {'dimensions': dict(group_key), 'column': column, 'year': int(column) if column.isdecimal() else None,
               'value': value, 'unit': unit, 'count': bucket['count'], 'missing': bucket['missing']}
        if emission is not None:
            row['emission'] = emission
        result.append(row)
    return result


def apply_transform(rows, transform):
    if transform in (None, 'none', 'pivot'):
        return rows
    by_group = defaultdict(list)
    for row in rows:
        by_group[tuple(sorted(row['dimensions'].items()))].append(row)
    for group_rows in by_group.values():
        group_rows.sort(key=lambda row: (str(row['column'])))
        cumulative = 0
        previous = None
        previous_year = None
        first = next((row['value'] for row in group_rows if is_number(row['value'])), None)
        for row in group_rows:
            value = row['value']
            if transform == 'cumulative':
                if is_number(value):
                    cumulative += value
                    row['cumulative'] = cumulative
                else:
                    row['cumulative'] = None
            elif transform == 'growth':
                row['growth'] = (value - first) / abs(first) * 100 if is_number(value) and first else None
            elif transform == 'yoy':
                adjacent = previous_year is not None and row['year'] == previous_year + 1
                row['yoy_change'] = value - previous if adjacent and is_number(value) and is_number(previous) else None
                row['yoy_percent'] = row['yoy_change'] / abs(previous) * 100 if row['yoy_change'] is not None and previous else None
                previous_year = row['year']
            elif transform != 'share':
                raise ValueError('Unknown transform')
            previous = value
    if transform == 'share':
        totals = defaultdict(float)
        signatures = {}
        for row in rows:
            signature = (row.get('unit'), row.get('emission'))
            check_units(signatures.setdefault(row['column'], signature), signature)
            if is_number(row['value']):
                totals[row['column']] += row['value']
        for row in rows:
            row['denominator'] = total = totals[row['column']]
            row['share'] = row['value'] / total if is_number(row['value']) and total else None
    return rows


def sum_by_dimension(rows, years, dimension, filters=None):
    result = defaultdict(float)
    wanted = filters or {}
    for row in rows:
        dims = dims_of(row)
        if any(str(dims.get(key)) != str(value) for key, value in wanted.items()):
            continue
        for year in years:
            value = row.get(str(year))
            if is_number(value):
                result[(dims.get(dimension), year)] += value
    return result


def renewable_rows(model, run, years, renewable_technologies, denominator_technologies=None,
                   exclude_technologies=None, commodity=None, filters=None, group_by=None):
    """Use the same filtered production population for the denominator and its renewable subset."""
    if not renewable_technologies:
        raise ValueError('renewable_share needs explicit renewable_technologies (TechIds or codes)')
    renewable = resolve_technologies(model, renewable_technologies)
    wanted = normalize_filters(model, filters)
    comm = resolve_commodity(model, commodity)
    if 'Comm' in wanted:
        choices = wanted.pop('Comm')
        if len(choices) != 1 or (comm and comm['Comm'] not in choices):
            raise ValueError('Select one consistent commodity for renewable_share')
        comm = resolve_commodity(model, next(iter(choices)))
    if denominator_technologies is not None:
        denominator = resolve_technologies(model, denominator_technologies)
    elif comm:
        denominator = [item for item in model.config['osy-tech'] if comm['CommId'] in item.get('OAR', [])]
    else:
        raise ValueError('Supply denominator_technologies or a commodity for renewable_share')
    excluded = {item['Tech'] for item in resolve_technologies(model, exclude_technologies)}
    tech_filter = wanted.pop('Tech', None)
    codes = [item['Tech'] for item in denominator if item['Tech'] not in excluded
             and (tech_filter is None or item['Tech'] in tech_filter)]
    if not codes:
        raise ValueError('No denominator technologies remain for renewable_share')
    renewable_codes = [item['Tech'] for item in renewable if item['Tech'] in codes]
    selection = {name: list(values) for name, values in wanted.items()}
    selection['Tech'] = codes
    if comm:
        selection['Comm'] = comm['Comm']
    groups = {normalize_dimension_name(name) for name in group_by or ()} - {'Tech'}
    production = aggregate_rows(model, get_rows(model, run, 'PBT_y'), years, ['Tech', *groups], selection,
                                variable='PBT_y', require_unique=True)
    grouped = {}
    for row in production:
        dims = dict(row['dimensions'])
        tech = dims.pop('Tech')
        key = (tuple(dims.items()), row['column'])
        item = grouped.setdefault(key, {
            'dimensions': dims, 'year': row['year'], 'column': row['column'], 'unit': row['unit'],
            'commodity': comm['Comm'] if comm else dims.get('Comm'), 'numerator': 0, 'denominator': 0,
            'renewable_technologies': renewable_codes, 'denominator_technologies': codes, 'missing': 0,
            'assumptions': ['Fraction of selected PBT_y production from renewable technologies. '
                            'Exclusions apply to both totals; no automatic transmission or storage exclusions.'],
        })
        check_units(item['unit'], row['unit'])
        item['missing'] += row['missing']
        if is_number(row['value']):
            item['denominator'] += row['value']
            if tech in renewable_codes:
                item['numerator'] += row['value']
    for item in grouped.values():
        item['share'] = item['numerator'] / item['denominator'] if item['denominator'] else None
    return sorted(grouped.values(), key=lambda row: row['year'])


def register(api):
    from analysis_tools import effective

    ws = api.workspace

    @api.tool
    def query_results(run: str, variable: str, year: int | None = None, years: list[int] | None = None,
                      filters: dict | None = None, group_by: list[str] | None = None,
                      aggregation: str = 'sum', transform: str = 'none', weight_variable: str | None = None,
                      sort_by: str | None = None, sort_desc: bool = True, top_n: int | None = None,
                      offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Aggregate compatible saved values. Shares use all filtered groups per year; yoy requires adjacent selected years. OV is one full-horizon value."""
        model = ws.model()
        selected = ['ObjectiveValue'] if variable == 'OV' else selected_years(model, year, years)
        rows = get_rows(model, run, variable)
        weight_rows = get_rows(model, run, weight_variable) if weight_variable else None
        result_rows = aggregate_rows(model, rows, selected, group_by, filters, aggregation, weight_rows,
                                     weight_variable, variable=variable)
        result_rows = apply_transform(result_rows, transform)
        if sort_by:
            if sort_by not in ('value', 'column', 'label'):
                raise ValueError("sort_by must be 'value', 'column', or 'label'")
            def sort_key(row):
                if sort_by == 'value':
                    return (row['value'] is None, row['value'])
                if sort_by == 'column':
                    return str(row['column'])
                return str(row['dimensions'])
            result_rows = sorted(result_rows, key=sort_key, reverse=sort_desc)
        if top_n is not None:
            if top_n < 1:
                raise ValueError('top_n must be positive')
            result_rows = result_rows[:top_n]
        page = api.page(result_rows, offset, limit)
        page.update({'run': run, 'variable': variable, 'aggregation': aggregation, 'transform': transform,
                     'result_status': model.result_status(run)})
        if variable == 'OV':
            page['assumptions'] = OBJECTIVE_ASSUMPTIONS
        elif transform == 'yoy':
            page['assumptions'] = ['YoY requires a numeric observation for the preceding calendar year in the selection.']
        elif transform == 'share':
            page['assumptions'] = ['Share is a fraction of the filtered column total before ranking or pagination.']
        if transform == 'pivot' and len(result_rows) <= 1000:
            labels = []
            columns = [str(year) for year in selected]
            matrix = []
            grouped = defaultdict(dict)
            for row in result_rows:
                label = ', '.join(f'{key}={value}' for key, value in sorted(row['dimensions'].items())) or 'Total'
                if label not in labels:
                    labels.append(label)
                grouped[label][row['column']] = row['value']
            for label in labels:
                matrix.append([grouped[label].get(column) for column in columns])
            page['pivot'] = {'index': labels, 'columns': columns, 'values': matrix}
        return page

    @api.tool
    def energy_balance(run: str, year: int | None = None, years: list[int] | None = None,
                       commodity: str | None = None, offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Annual commodity balance: production - use - capacity inputs - specified annual demand - timeslice demand."""
        model = ws.model()
        selected = selected_years(model, year, years)
        comm = resolve_commodity(model, commodity) if commodity else None
        production = sum_by_dimension(get_rows(model, run, 'PBT_y'), selected, 'Comm')
        use = sum_by_dimension(get_rows(model, run, 'UBT_y'), selected, 'Comm')
        demand = sum_by_dimension(get_rows(model, run, 'D'), selected, 'Comm')
        itnc = sum_by_dimension(get_rows(model, run, 'ITNC'), selected, 'Comm')
        ittc = sum_by_dimension(get_rows(model, run, 'ITTC'), selected, 'Comm')
        aad_data = effective(model, run).get('AAD', {})
        aad = {}
        for identity, values in aad_data.items():
            comm_id = dict(identity).get('CommId')
            comm_item = entity_maps(model)['osy-comm'][0].get(comm_id)
            if comm_item:
                for selected_year in selected:
                    aad[(comm_item['Comm'], selected_year)] = values.get(str(selected_year)) or 0
        _, comm_by_code, _ = entity_maps(model)['osy-comm']
        rows = []
        commodities = [comm['Comm']] if comm else sorted(comm_by_code)
        for code in commodities:
            item = comm_by_code[code]
            for selected_year in selected:
                prod = production.get((code, selected_year), 0)
                used = use.get((code, selected_year), 0)
                specified = aad.get((code, selected_year), 0)
                timeslice_demand = demand.get((code, selected_year), 0)
                inputs = itnc.get((code, selected_year), 0) + ittc.get((code, selected_year), 0)
                rows.append({
                    'commodity': code, 'commodity_id': item['CommId'], 'unit': item.get('UnitId'),
                    'year': selected_year, 'column': str(selected_year), 'production': prod, 'use': used,
                    'input_to_capacity': inputs, 'specified_annual_demand': specified,
                    'timeslice_demand': timeslice_demand,
                    'slack': prod - used - inputs - specified - timeslice_demand,
                })
        return api.page(rows, offset, limit)

    @api.tool
    def renewable_share(run: str, renewable_technologies: list[str], denominator_technologies: list[str] | None = None,
                        exclude_technologies: list[str] | None = None, year: int | None = None, years: list[int] | None = None,
                        commodity: str | None = None, offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Fraction of production from renewable technologies. Choose a commodity or compatible denominator_technologies; exclude transmission/storage explicitly."""
        model = ws.model()
        selected = selected_years(model, year, years)
        rows = renewable_rows(model, run, selected, renewable_technologies, denominator_technologies,
                              exclude_technologies, commodity)
        return api.page(rows, offset, limit)

    @api.tool
    def emission_intensity(run: str, emission: str, denominator: str = 'production', year: int | None = None,
                           years: list[int] | None = None, technologies: list[str] | None = None,
                           denominator_technologies: list[str] | None = None, commodity: str | None = None,
                           offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Emissions per unit of explicit production or activity. Use one emission; do not sum overlapping inventories."""
        model = ws.model()
        selected = selected_years(model, year, years)
        emission_item = resolve_emission(model, emission)
        numerator_techs = resolve_technologies(model, technologies) if technologies else model.config.get('osy-tech', [])
        numerator_codes = {item['Tech'] for item in numerator_techs}
        emissions = defaultdict(float)
        for row in get_rows(model, run, 'ATE'):
            dims = dims_of(row)
            if dims.get('Emi') != emission_item['Emis'] or dims.get('Tech') not in numerator_codes:
                continue
            for selected_year in selected:
                if is_number(row.get(str(selected_year))):
                    emissions[selected_year] += row[str(selected_year)]
        rows = []
        if denominator == 'production':
            comm = resolve_commodity(model, commodity) if commodity else None
            if denominator_technologies:
                denom_techs = resolve_technologies(model, denominator_technologies)
            elif comm:
                denom_techs = [item for item in model.config.get('osy-tech', []) if comm['CommId'] in item.get('OAR', [])]
                if not denom_techs:
                    raise ValueError('No technologies produce the selected commodity')
            else:
                raise ValueError('Supply denominator_technologies or commodity for production intensity')
            _, comm_by_code, _ = entity_maps(model)['osy-comm']
            denom = defaultdict(float)
            denom_codes = {item['Tech'] for item in denom_techs}
            for row in get_rows(model, run, 'PBT_y'):
                dims = dims_of(row)
                if dims.get('Tech') not in denom_codes or (comm and dims.get('Comm') != comm['Comm']):
                    continue
                unit = comm_by_code.get(dims.get('Comm'), {}).get('UnitId')
                for selected_year in selected:
                    if is_number(row.get(str(selected_year))):
                        denom[(selected_year, unit)] += row[str(selected_year)]
            for selected_year in selected:
                for unit in sorted({u for y, u in denom if y == selected_year}, key=str):
                    denominator_total = denom[(selected_year, unit)]
                    rows.append({'year': selected_year, 'column': str(selected_year), 'emission': emission_item['Emis'],
                                 'emission_unit': emission_item.get('UnitId'), 'unit': unit,
                                 'intensity': emissions[selected_year] / denominator_total if denominator_total else None,
                                 'numerator': emissions[selected_year], 'denominator': denominator_total,
                                 'denominator_kind': 'production'})
        elif denominator == 'activity':
            denom_techs = resolve_technologies(model, denominator_technologies) if denominator_technologies else numerator_techs
            by_unit = defaultdict(list)
            for item in denom_techs:
                by_unit[item.get('ActUnitId')].append(item)
            activity = defaultdict(float)
            for row in get_rows(model, run, 'TATABM'):
                dims = dims_of(row)
                for selected_year in selected:
                    if is_number(row.get(str(selected_year))):
                        activity[(dims.get('Tech'), selected_year)] += row[str(selected_year)]
            for unit, techs in by_unit.items():
                codes = {item['Tech'] for item in techs}
                for selected_year in selected:
                    numerator = sum(row.get(str(selected_year)) or 0 for row in get_rows(model, run, 'ATE')
                                    if dims_of(row).get('Emi') == emission_item['Emis'] and dims_of(row).get('Tech') in codes and is_number(row.get(str(selected_year))))
                    denominator_total = sum(activity.get((code, selected_year), 0) for code in codes)
                    rows.append({'year': selected_year, 'column': str(selected_year), 'emission': emission_item['Emis'],
                                 'emission_unit': emission_item.get('UnitId'), 'unit': unit,
                                 'intensity': numerator / denominator_total if denominator_total else None,
                                 'numerator': numerator, 'denominator': denominator_total, 'denominator_kind': 'activity'})
        else:
            raise ValueError("denominator must be 'production' or 'activity'")
        return api.page(rows, offset, limit)

    @api.tool
    def capacity_mix(run: str, year: int | None = None, years: list[int] | None = None,
                     technologies: list[str] | None = None, offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Installed capacity shares grouped by each technology's declared capacity unit."""
        model = ws.model()
        selected = selected_years(model, year, years)
        techs = resolve_technologies(model, technologies) if technologies else model.config.get('osy-tech', [])
        codes = {item['Tech']: item for item in techs}
        grouped = defaultdict(float)
        for row in get_rows(model, run, 'TCA'):
            dims = dims_of(row)
            if dims.get('Tech') not in codes:
                continue
            for selected_year in selected:
                if is_number(row.get(str(selected_year))):
                    grouped[(dims.get('Tech'), selected_year)] += row[str(selected_year)]
        totals = defaultdict(float)
        for (code, selected_year), value in grouped.items():
            totals[(codes[code].get('CapUnitId'), selected_year)] += value
        rows = []
        for (code, selected_year), value in sorted(grouped.items()):
            item = codes[code]
            total = totals[(item.get('CapUnitId'), selected_year)]
            rows.append({'technology': code, 'technology_id': item['TechId'], 'unit': item.get('CapUnitId'),
                         'year': selected_year, 'column': str(selected_year), 'capacity': value,
                         'value': value, 'total': total, 'share': value / total if total else None})
        return api.page(rows, offset, limit)

    @api.tool
    def generation_mix(run: str, year: int | None = None, years: list[int] | None = None,
                       commodity: str | None = None, technologies: list[str] | None = None,
                       offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Production shares by technology within each commodity and year."""
        model = ws.model()
        selected = selected_years(model, year, years)
        comm = resolve_commodity(model, commodity) if commodity else None
        tech_codes = {item['Tech'] for item in resolve_technologies(model, technologies)} if technologies else None
        grouped = defaultdict(float)
        for row in get_rows(model, run, 'PBT_y'):
            dims = dims_of(row)
            if tech_codes is not None and dims.get('Tech') not in tech_codes:
                continue
            if comm and dims.get('Comm') != comm['Comm']:
                continue
            for selected_year in selected:
                if is_number(row.get(str(selected_year))):
                    grouped[(dims.get('Tech'), dims.get('Comm'), selected_year)] += row[str(selected_year)]
        _, comm_by_code, _ = entity_maps(model)['osy-comm']
        totals = defaultdict(float)
        for (_, comm_code, selected_year), value in grouped.items():
            totals[(comm_code, selected_year)] += value
        rows = []
        for (tech_code, comm_code, selected_year), value in sorted(grouped.items()):
            total = totals[(comm_code, selected_year)]
            rows.append({'technology': tech_code, 'commodity': comm_code,
                         'unit': comm_by_code.get(comm_code, {}).get('UnitId'),
                         'year': selected_year, 'column': str(selected_year), 'generation': value,
                         'value': value, 'total': total, 'share': value / total if total else None})
        return api.page(rows, offset, limit)

    @api.tool
    def technology_cost(run: str, year: int | None = None, years: list[int] | None = None,
                        technologies: list[str] | None = None, include_salvage: bool = True,
                        offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Annual technology cost components: AIC + AFOC + AVOC + TEP - SV (when include_salvage)."""
        model = ws.model()
        selected = selected_years(model, year, years)
        techs = resolve_technologies(model, technologies) if technologies else model.config.get('osy-tech', [])
        codes = {item['Tech']: item for item in techs}
        components = {}
        for variable in ('AIC', 'AFOC', 'AVOC', 'TEP', 'SV'):
            try:
                rows = get_rows(model, run, variable)
            except ValueError:
                if variable == 'SV':
                    rows = []
                else:
                    raise
            values = defaultdict(float)
            for row in rows:
                dims = dims_of(row)
                if dims.get('Tech') not in codes:
                    continue
                for selected_year in selected:
                    if is_number(row.get(str(selected_year))):
                        values[(dims.get('Tech'), selected_year)] += row[str(selected_year)]
            components[variable] = values
        rows = []
        keys = sorted({key for values in components.values() for key in values})
        for code, selected_year in keys:
            item = codes[code]
            parts = {variable: components[variable].get((code, selected_year), 0) for variable in components}
            total = parts['AIC'] + parts['AFOC'] + parts['AVOC'] + parts['TEP'] - (parts['SV'] if include_salvage else 0)
            rows.append({'technology': code, 'technology_id': item['TechId'], 'year': selected_year,
                         'column': str(selected_year), 'components': parts, 'total': total, 'value': total})
        result = api.page(rows, offset, limit)
        result.update({'currency': model.config.get('osy-currency'), 'unit': f"million {model.config.get('osy-currency', '')}/year".strip(),
                       'formula': 'AIC + AFOC + AVOC + TEP - SV' if include_salvage else 'AIC + AFOC + AVOC + TEP'})
        return result

    @api.tool
    def marginal_analysis(run: str, variable: str = 'EBTs_d', year: int | None = None, years: list[int] | None = None,
                          commodity: str | None = None, offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Report saved dual values with degeneracy/MILP caveats; use one dual family consistently."""
        model = ws.model()
        selected = selected_years(model, year, years)
        comm = resolve_commodity(model, commodity) if commodity else None
        rows = []
        for row in get_rows(model, run, variable):
            dims = dims_of(row)
            if comm and dims.get('Comm') != comm['Comm']:
                continue
            for selected_year in selected:
                value = row.get(str(selected_year))
                if is_number(value):
                    rows.append({'dimensions': dims, 'year': selected_year, 'column': str(selected_year), 'value': value})
        result = api.page(rows, offset, limit)
        result.update({'variable': variable, 'notes': [
            'Duals can be degenerate across parallel balance rows; do not sum dual families.',
            'Integer technology units can make CBC duals post-MILP approximations.',
            'Units follow the dual catalog, normally million currency per commodity unit.',
        ]})
        return result

    @api.tool
    def abatement_cost(policy_run: str, reference_run: str, emission: str, year: int | None = None,
                       years: list[int] | None = None, technologies: list[str] | None = None) -> api.Result:
        """Incremental abatement cost: delta objective / avoided emissions for one explicit emission."""
        model = ws.model()
        selected = selected_years(model, year, years)
        emission_item = resolve_emission(model, emission)
        tech_codes = {item['Tech'] for item in resolve_technologies(model, technologies)} if technologies else None

        def objective(run):
            rows = get_rows(model, run, 'OV')
            return rows[0].get('ObjectiveValue')
        def emissions_total(run):
            total = 0
            for row in get_rows(model, run, 'ATE'):
                dims = dims_of(row)
                if dims.get('Emi') != emission_item['Emis'] or (tech_codes is not None and dims.get('Tech') not in tech_codes):
                    continue
                for selected_year in selected:
                    if is_number(row.get(str(selected_year))):
                        total += row[str(selected_year)]
            return total
        reference_objective, policy_objective = objective(reference_run), objective(policy_run)
        reference_emissions, policy_emissions = emissions_total(reference_run), emissions_total(policy_run)
        delta_cost = policy_objective - reference_objective
        avoided = reference_emissions - policy_emissions
        million_per_unit = delta_cost / avoided if avoided else None
        if emission_item.get('UnitId') == 'kTon' and million_per_unit is not None:
            abatement_cost = million_per_unit * 1000
            unit = f"{model.config.get('osy-currency', '')}/t"
        else:
            abatement_cost = million_per_unit
            unit = f"million {model.config.get('osy-currency', '')} per {emission_item.get('UnitId', '')}".strip()
        return {'policy_run': policy_run, 'reference_run': reference_run, 'emission': emission_item['Emis'],
                'emission_unit': emission_item.get('UnitId'), 'currency': model.config.get('osy-currency'),
                'years': selected, 'reference_objective': reference_objective, 'policy_objective': policy_objective,
                'delta_cost': delta_cost, 'reference_emissions': reference_emissions,
                'policy_emissions': policy_emissions, 'avoided_emissions': avoided,
                'abatement_cost': abatement_cost, 'abatement_cost_million_per_unit': million_per_unit,
                'unit': unit,
                'notes': ['Objective includes emissions-penalty transfers when EP is active; interpret as gross abatement cost.']}

    @api.tool
    def energy_dependency(run: str, commodity: str, import_technologies: list[str], year: int | None = None,
                          years: list[int] | None = None, offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Production share from explicitly classified import technologies for one commodity."""
        model = ws.model()
        selected = selected_years(model, year, years)
        comm = resolve_commodity(model, commodity)
        imports = resolve_technologies(model, import_technologies)
        import_codes = {item['Tech'] for item in imports}
        grouped = defaultdict(lambda: [0, 0])
        for row in get_rows(model, run, 'PBT_y'):
            dims = dims_of(row)
            if dims.get('Comm') != comm['Comm']:
                continue
            for selected_year in selected:
                value = row.get(str(selected_year))
                if is_number(value):
                    grouped[selected_year][1] += value
                    if dims.get('Tech') in import_codes:
                        grouped[selected_year][0] += value
        rows = []
        for selected_year in selected:
            imported, total = grouped.get(selected_year, (0, 0))
            rows.append({'year': selected_year, 'column': str(selected_year), 'commodity': comm['Comm'],
                         'unit': comm.get('UnitId'), 'import_production': imported, 'total_production': total,
                         'share': imported / total if total else None,
                         'import_technologies': [item['Tech'] for item in imports],
                         'definition': 'Explicit import-technology production / total production of the commodity.'})
        return api.page(rows, offset, limit)

    @api.tool
    def stranded_capacity(run: str, year: int | None = None, years: list[int] | None = None,
                          technologies: list[str] | None = None, offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Idle-capacity proxy: installed capacity with zero annual activity. MUIO does not export stranded book value."""
        model = ws.model()
        selected = selected_years(model, year, years)
        techs = resolve_technologies(model, technologies) if technologies else model.config.get('osy-tech', [])
        codes = {item['Tech']: item for item in techs}
        activity = defaultdict(float)
        for row in get_rows(model, run, 'TATABM'):
            dims = dims_of(row)
            if dims.get('Tech') in codes:
                for selected_year in selected:
                    if is_number(row.get(str(selected_year))):
                        activity[(dims.get('Tech'), selected_year)] += row[str(selected_year)]
        rows = []
        for row in get_rows(model, run, 'TCA'):
            dims = dims_of(row)
            if dims.get('Tech') not in codes:
                continue
            for selected_year in selected:
                capacity = row.get(str(selected_year))
                if is_number(capacity) and capacity > 0 and activity.get((dims.get('Tech'), selected_year), 0) == 0:
                    item = codes[dims.get('Tech')]
                    rows.append({'technology': dims.get('Tech'), 'technology_id': item['TechId'], 'unit': item.get('CapUnitId'),
                                 'year': selected_year, 'column': str(selected_year), 'idle_capacity': capacity,
                                 'capacity': capacity, 'value': capacity, 'activity': 0,
                                 'definition': 'Installed capacity with zero solved annual activity.'})
        result = api.page(rows, offset, limit)
        result['notes'] = ['This is an idle-capacity proxy, not stranded book value; MUIO does not export vintage book value.']
        return result

    @api.tool
    def technology_utilization(run: str, year: int | None = None, years: list[int] | None = None,
                               technologies: list[str] | None = None, offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Activity divided by TCA*CAU*weighted CF*AF using effective input parameters."""
        model = ws.model()
        selected = selected_years(model, year, years)
        techs = resolve_technologies(model, technologies) if technologies else model.config.get('osy-tech', [])
        codes = {item['Tech']: item for item in techs}
        capacity = {}
        for row in get_rows(model, run, 'TCA'):
            dims = dims_of(row)
            if dims.get('Tech') in codes:
                for selected_year in selected:
                    if is_number(row.get(str(selected_year))):
                        capacity[(dims.get('Tech'), selected_year)] = row[str(selected_year)]
        activity = defaultdict(float)
        for row in get_rows(model, run, 'TATABM'):
            dims = dims_of(row)
            if dims.get('Tech') in codes:
                for selected_year in selected:
                    if is_number(row.get(str(selected_year))):
                        activity[(dims.get('Tech'), selected_year)] += row[str(selected_year)]
        eff = effective(model, run)

        def scalar_map(parameter, id_key):
            result = {}
            for identity, values in eff.get(parameter, {}).items():
                ids = dict(identity)
                if id_key in ids:
                    result[ids[id_key]] = values
            return result
        cau = {}
        for identity, values in eff.get('CAU', {}).items():
            ids = dict(identity)
            if 'TechId' in ids:
                cau[ids['TechId']] = values
            else:
                # RT grids store CAU as one mapping keyed by TechId.
                for tech_id, value in values.items():
                    if tech_id in {item['TechId'] for item in techs}:
                        cau[tech_id] = {'value': value}
        af = scalar_map('AF', 'TechId')
        cf = {}
        for identity, values in eff.get('CF', {}).items():
            ids = dict(identity)
            if 'TechId' in ids and 'TsId' in ids:
                cf[(ids['TechId'], ids['TsId'])] = values
        ys = {}
        for identity, values in eff.get('YS', {}).items():
            ids = dict(identity)
            if 'TsId' in ids:
                ys[ids['TsId']] = values
        ts_ids = [item['TsId'] for item in model.config.get('osy-ts', [])]
        rows = []
        for item in techs:
            for selected_year in selected:
                cap = capacity.get((item['Tech'], selected_year))
                act = activity.get((item['Tech'], selected_year), 0)
                cau_value = (cau.get(item['TechId']) or {}).get('value', 1)
                af_value = (af.get(item['TechId']) or {}).get(str(selected_year), 1)
                weighted_cf = 0
                used_cf = False
                for ts_id in ts_ids:
                    cf_value = (cf.get((item['TechId'], ts_id)) or {}).get(str(selected_year))
                    ys_value = (ys.get(ts_id) or {}).get(str(selected_year))
                    if is_number(cf_value) and is_number(ys_value):
                        weighted_cf += cf_value * ys_value
                        used_cf = True
                if not used_cf:
                    weighted_cf = 1
                denominator = cap * cau_value * weighted_cf * af_value if is_number(cap) else None
                rows.append({'technology': item['Tech'], 'technology_id': item['TechId'], 'unit': item.get('ActUnitId'),
                             'capacity_unit': item.get('CapUnitId'), 'year': selected_year, 'column': str(selected_year),
                             'activity': act, 'capacity': cap, 'cau': cau_value,
                             'weighted_capacity_factor': weighted_cf, 'availability_factor': af_value,
                             'denominator': denominator,
                             'utilization': act / denominator if denominator else None,
                             'value': act / denominator if denominator else None})
        return api.page(rows, offset, limit)
