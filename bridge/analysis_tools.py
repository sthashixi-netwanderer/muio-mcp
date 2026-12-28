"""Dimension-aware comparison and checks on the effective values of a run."""
import math
from collections import defaultdict

from analytics import (OBJECTIVE_ASSUMPTIONS, aggregate_rows, check_units, entity_maps,
                       normalize_filters, renewable_rows, result_unit)
from workspace import grid_files, read


def series(model, run, variable, year=None, filters=None):
    result = {}
    wanted = normalize_filters(model, filters)
    for row in model.result(run, variable):
        dims = {k: v for k, v in row.items() if not k.isdecimal() and k != 'ObjectiveValue'}
        if any(str(dims.get(k)) not in values for k, values in wanted.items()):
            continue
        for key, value in row.items():
            if key in dims or (year is not None and key != 'ObjectiveValue' and key != str(year)):
                continue
            identity = (tuple(sorted(dims.items())), key)
            if identity in result:
                raise ValueError('Ambiguous pivot row. Inspect the raw result table')
            result[identity] = value
    return result


def compare(model, left, right, variable, year, filters):
    a, b = (series(model, r, variable, year, None if variable == 'OV' else filters) for r in (left, right))
    if not a and not b:
        raise ValueError('No matching observations. Check filter names and year')
    maps = entity_maps(model)
    for key in sorted(a.keys() | b.keys(), key=str):
        x, y = a.get(key), b.get(key)
        delta = None if x is None or y is None else y - x
        yield dict(dimensions=dict(key[0]), column=key[1], unit=result_unit(model, maps, variable, dict(key[0])),
                   left=x, right=y, delta=delta,
                   percent=None if not x or delta is None else delta / abs(x) * 100)


METRIC_ALIASES = {
    'system_cost': 'OV', 'objective': 'OV', 'ov': 'OV',
    'emissions': 'ATE', 'emission': 'ATE', 'annual_emissions': 'ATE',
    'installed_capacity': 'TCA', 'capacity': 'TCA',
    'generation': 'PBT_y', 'electricity_generation': 'PBT_y', 'production': 'PBT_y',
    'demand': 'D', 'activity': 'TATABM',
}
DEFAULT_GROUPS = {
    'OV': (), 'ATE': ('Emi',), 'TCA': ('Tech',), 'PBT_y': ('Tech', 'Comm'),
    'D': ('Comm', 'Ts'), 'TATABM': ('Tech',),
}


def _metric_grouped(model, run, metric, years, filters, group_by, share_options):
    name = str(metric).replace('-', '_').lower()

    def key(row):
        return tuple(sorted(row['dimensions'].items())), row['column']

    def totals(variable, groups):
        return aggregate_rows(model, model.result(run, variable), years, groups, filters,
                              variable=variable, require_unique=True)

    if name == 'renewable_share':
        rows = renewable_rows(model, run, years, filters=filters, group_by=group_by, **share_options)
        return {key(row): dict(row, value=row['share']) for row in rows}
    if name in ('costs', 'total_cost', 'objective_components', 'technology_costs'):
        groups = group_by if group_by is not None else ('Tech',)
        combined = {}
        for variable, sign in [('AIC', 1), ('AFOC', 1), ('AVOC', 1), ('TEP', 1), ('SV', -1)]:
            for row in totals(variable, groups):
                item = combined.setdefault(key(row), {'value': 0, 'missing': 0, 'unit': row['unit']})
                item['value'] += sign * (row['value'] or 0)
                item['missing'] += row['missing']
        return combined
    variable = METRIC_ALIASES.get(name, metric)
    groups = tuple(group_by) if group_by is not None else DEFAULT_GROUPS.get(variable, ())
    return {key(row): row for row in totals(variable, groups)}


def compare_metrics(model, left, right, metrics, years, filters, group_by, include_percentage,
                    renewable_technologies=None, denominator_technologies=None, exclude_technologies=None,
                    commodity=None):
    selected = years or model.config.get('osy-years', [])
    share_options = dict(renewable_technologies=renewable_technologies, denominator_technologies=denominator_technologies,
                         exclude_technologies=exclude_technologies, commodity=commodity)
    rows = []
    for metric in metrics:
        left_grouped, right_grouped = (_metric_grouped(model, run, metric, selected, filters, group_by, share_options)
                                       for run in (left, right))
        for key in sorted(left_grouped.keys() | right_grouped.keys(), key=str):
            group_tuple, column = key
            lhs, rhs = left_grouped.get(key, {}), right_grouped.get(key, {})
            if lhs and rhs:
                check_units((lhs['unit'], lhs.get('emission')), (rhs['unit'], rhs.get('emission')))
            source = lhs or rhs
            a, b = lhs.get('value'), rhs.get('value')
            delta = None if a is None or b is None else b - a
            percent = delta / abs(a) * 100 if include_percentage and a and delta is not None else None
            row = {
                'metric': metric, 'dimensions': dict(group_tuple), 'column': column, 'unit': source['unit'],
                'left': a, 'right': b, 'delta': delta, 'percent': percent,
                'missing_left': lhs.get('missing', 0), 'missing_right': rhs.get('missing', 0),
            }
            if column == 'ObjectiveValue':
                row['assumptions'] = OBJECTIVE_ASSUMPTIONS
            if 'share' in source:
                row.update(unit='fraction', denominator_unit=source['unit'], commodity=source['commodity'],
                           left_numerator=lhs.get('numerator'), right_numerator=rhs.get('numerator'),
                           left_denominator=lhs.get('denominator'), right_denominator=rhs.get('denominator'),
                           renewable_technologies=source['renewable_technologies'],
                           denominator_technologies=source['denominator_technologies'], assumptions=source['assumptions'])
            rows.append(row)
    return rows


def active(model, run):
    model.run_path(run)
    return [s['ScenarioId'] for s in model.runs[run]['Scenarios'] if s['Active']]


def effective(model, run):
    order = active(model, run)
    result = {}
    for file in grid_files(model.path):
        for parameter, scenarios in read(file).items():
            table = result[parameter] = {}
            for sid in order:
                for row in scenarios[sid]:
                    identity = tuple(sorted((k, v) for k, v in row.items() if k.endswith('Id')))
                    values = table.setdefault(identity, {})
                    for key, value in row.items():
                        if not key.endswith('Id') and (value is not None or key not in values):
                            values[key] = value
    return result


def inspect_inputs(model, run, jump, comprehensive=False):
    data = effective(model, run)
    issues = []

    def report(code, message, **details):
        issues.append(dict(code=code, message=message, **details))

    for low, high in [('TAMinC', 'TAMaxC'), ('TAMinCI', 'TAMaxCI'), ('TAL', 'TAU'),
                      ('TMPAL', 'TMPAU'), ('TAMLL', 'TAMUL'), ('RC', 'TAMaxC')]:
        for identity, values in data.get(low, {}).items():
            for key, floor in values.items():
                ceiling = data.get(high, {}).get(identity, {}).get(key)
                if floor is not None and ceiling not in (None, -1) and floor > ceiling:
                    report('bounds', f'{low} exceeds {high}. Check both limits', dimensions=dict(identity),
                           column=key, lower=floor, upper=ceiling)
    for parameter, rows in data.items():
        for identity, values in rows.items():
            previous = None
            for key, value in sorted(values.items()):
                info = dict(parameter=parameter, dimensions=dict(identity), column=key)
                if value is None or not math.isfinite(value):
                    report('missing', 'Supply a finite base value', **info)
                elif parameter in ('AF', 'CF', 'SDP', 'YS') and not 0 <= value <= 1:
                    report('fraction', 'Expected a fraction between zero and one', value=value, **info)
                elif key.isdecimal() and previous and abs(value - previous) > abs(previous) * jump:
                    report('jump', 'Review this annual change', previous=previous, value=value, **info)
                previous = value
    years = model.config['osy-years']
    for year in years:
        total = sum(row.get(year) or 0 for row in data.get('YS', {}).values())
        if not math.isclose(total, 1, abs_tol=1e-6):
            report('timeslices', 'YearSplit should sum to one', column=year, total=total)
    units = {c['CommId']: c['UnitId'] for c in model.config['osy-comm']}
    links = defaultdict(set)
    for tech in model.config['osy-tech']:
        if not tech['IAR'] and not tech['OAR']:
            report('disconnected', 'Technology has no input or output', technology=tech['Tech'])
        for kind in ('IAR', 'OAR'):
            for commodity in tech[kind]:
                links[commodity].add(kind)
                if commodity not in units:
                    report('missing_link', 'Unknown commodity', technology=tech['Tech'], commodity=commodity)
    for comm, unit in units.items():
        if not unit or not links[comm]:
            report('commodity', 'Check commodity unit and connections', commodity=comm, unit=unit)
    for param in ('AAD', 'SAD'):
        for identity, values in data.get(param, {}).items():
            comm = dict(identity)['CommId']
            if 'OAR' not in links[comm] and any((v or 0) > 0 for v in values.values()):
                report('unsupplied', 'Positive demand has no producer', commodity=comm, parameter=param)
    rates = defaultdict(lambda: defaultdict(float))
    for param in ('IAR', 'OAR'):
        for identity, values in data.get(param, {}).items():
            ids = dict(identity)
            for year, value in values.items():
                rates[ids['TechId'], ids['MoId'], year, units.get(ids['CommId'])][param] += value or 0
    for (tech, mode, year, unit), pair in rates.items():
        if pair['IAR'] > 0 and pair['OAR'] > pair['IAR'] * 1.000001:
            report('ratio', 'Same-unit output exceeds input. Check conversion or heat pump assumptions',
                   technology=tech, mode=mode, year=year, unit=unit, ratio=pair['OAR']/pair['IAR'])
    if comprehensive:
        # A structural link alone cannot meet demand if all its ratios are zero.
        output = {(dict(ids)['CommId'], year) for ids, row in data.get('OAR', {}).items()
                  for year, value in row.items() if (value or 0) > 0}
        profiles = defaultdict(float)
        for ids, row in data.get('SDP', {}).items():
            for year, value in row.items():
                profiles[dict(ids)['CommId'], year] += value or 0
        demanded = set()
        for param in ('SAD', 'AAD'):
            for ids, row in data.get(param, {}).items():
                comm = dict(ids)['CommId']
                for year, value in row.items():
                    if (value or 0) <= 0:
                        continue
                    demanded.add((comm, year))
                    total = profiles[comm, year]
                    if param == 'SAD' and not math.isclose(total, 1, abs_tol=1e-6):
                        report('demand_profile', 'Positive specified demand requires a profile summing to one',
                               commodity=comm, column=year, total=total, parameter='SDP')
        for comm, year in sorted(demanded - output):
            if 'OAR' in links[comm]:
                report('no_positive_output', 'No linked production mode has a positive output ratio this year',
                       commodity=comm, column=year, parameter='OAR')
        years = [int(year) for year in model.config.get('osy-years', [])]
        for year in range(min(years), max(years) + 1) if years else []:
            if year not in years:
                report('missing_year', 'Planning horizon has a missing year', column=str(year))
        tech_ids = {tech['TechId'] for tech in model.config.get('osy-tech', [])}
        for storage in model.config.get('osy-stg', []):
            for key in ('TTS', 'TFS'):
                if storage.get(key) not in tech_ids:
                    report('storage_link', f"Storage {key} does not reference a known technology",
                           storage=storage.get('Stg'), field=key, value=storage.get(key))
        for constraint in model.config.get('osy-constraints', []):
            members = constraint.get('CM') or []
            if not members:
                report('constraint', 'Constraint has no member technologies', constraint=constraint.get('Con'))
            for tech_id in members:
                if tech_id not in tech_ids:
                    report('constraint', 'Constraint references an unknown technology',
                           constraint=constraint.get('Con'), technology=tech_id)
        nonnegative = {'CC', 'FC', 'VC', 'CCS', 'RC', 'TAMinC', 'TAMinCI', 'TAL', 'TMPAL',
                       'OL', 'CAU', 'SAD', 'AAD', 'IAR', 'OAR', 'MSC', 'RSC'}
        upper_limits = {'TAMaxC', 'TAMaxCI', 'TAU', 'TMPAU', 'TAMUL'}
        for parameter, rows in data.items():
            for identity, values in rows.items():
                for key, value in values.items():
                    if not isinstance(value, (int, float)):
                        continue
                    if parameter in nonnegative and value < 0:
                        report('negative', 'Expected a non-negative value', parameter=parameter,
                               dimensions=dict(identity), column=key, value=value)
                    elif parameter in upper_limits and value < 0 and value != -1:
                        report('negative', 'Expected a non-negative upper limit or -1 to disable it', parameter=parameter,
                               dimensions=dict(identity), column=key, value=value)
                    elif parameter == 'OL' and value <= 0:
                        report('lifetime', 'Operational life must be positive', dimensions=dict(identity), column=key, value=value)
        costs = defaultdict(dict)
        for parameter in ('CC', 'FC', 'VC'):
            for identity, values in data.get(parameter, {}).items():
                ids = dict(identity)
                if 'TechId' in ids:
                    costs[ids['TechId']][parameter, identity] = values
        tech_by_id = {tech['TechId']: tech.get('Tech') for tech in model.config.get('osy-tech', [])}
        for tech_id, parts in costs.items():
            def all_zero(parameter_parts):
                return all((value or 0) == 0 for values in parameter_parts.values() for value in values.values()
                           if isinstance(value, (int, float)))
            if parts and all(all_zero({parameter: values}) for parameter, values in parts.items()):
                report('zero_cost', 'Technology has zero capital, fixed, and variable costs in every selected year',
                       technology=tech_by_id.get(tech_id), technology_id=tech_id)
    return issues


def register(api):
    @api.tool
    def compare_results(left: str, right: str, variable: str = 'OV', year: int | None = None,
                        filters: dict[str, str | int] | None = None,
                        metrics: list[str] | None = None, years: list[int] | None = None,
                        group_by: list[str] | None = None, include_percentage: bool = True,
                        renewable_technologies: list[str] | None = None,
                        sort_by: str | None = None, top_n: int | None = None,
                        offset: api.Offset = 0, limit: api.Limit = 25, commodity: str | None = None,
                        denominator_technologies: list[str] | None = None,
                        exclude_technologies: list[str] | None = None) -> api.Result:
        """Compare one variable or grouped metrics. system_cost is full-horizon. For renewable_share supply renewable_technologies and a commodity (or filters.Comm) or compatible denominator_technologies. Exclude transmission/storage explicitly."""
        model = api.workspace.model()
        if metrics is None and years is None and group_by is None:
            rows = compare(model, left, right, variable, year, filters)
            return api.page(list(rows), offset, limit)
        selected_years = list(years or ([year] if year is not None else [])) or None
        rows = compare_metrics(model, left, right, metrics or [variable], selected_years, filters,
                               group_by, include_percentage, renewable_technologies, denominator_technologies,
                               exclude_technologies, commodity)
        if sort_by:
            keys = {
                'delta': lambda row: (row['delta'] is None, row['delta']),
                'delta_abs': lambda row: (row['delta'] is None, -abs(row['delta'] or 0)),
                'percent': lambda row: (row['percent'] is None, row['percent']),
                'percent_abs': lambda row: (row['percent'] is None, -abs(row['percent'] or 0)),
                'left': lambda row: (row['left'] is None, row['left']),
                'right': lambda row: (row['right'] is None, row['right']),
            }
            if sort_by not in keys:
                raise ValueError('sort_by must be delta, delta_abs, percent, percent_abs, left, or right')
            rows = sorted(rows, key=keys[sort_by])
        if top_n is not None:
            if top_n < 1:
                raise ValueError('top_n must be positive')
            rows = rows[:top_n]
        return api.page(rows, offset, limit)

    @api.tool
    def diagnose(run: str, jump: float = 1.0, offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Find potential infeasibility causes and anomalies in active grids. jump=1 flags changes over 100%."""
        if not math.isfinite(jump) or jump <= 0:
            raise ValueError('Use a positive finite threshold')
        issues = inspect_inputs(api.workspace.model(), run, jump)
        return api.page(issues, offset, limit)

    @api.tool
    def diagnose_model(run: str, level: str = 'standard', jump: float = 1.0,
                       offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Domain diagnostics for a run. level='comprehensive' adds storage/constraint/lifetime/negative/zero-cost checks."""
        if level not in ('standard', 'comprehensive'):
            raise ValueError("Use level='standard' or 'comprehensive'")
        if not math.isfinite(jump) or jump <= 0:
            raise ValueError('Use a positive finite threshold')
        issues = inspect_inputs(api.workspace.model(), run, jump, comprehensive=level == 'comprehensive')
        result = api.page(issues, offset, limit)
        result.update({'level': level, 'summary': dict(__import__('collections').Counter(issue['code'] for issue in issues))})
        return result

    @api.tool
    def diagnose_infeasibility(run: str, jump: float = 1.0,
                               offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Classify each page of findings into confirmed input conflicts and potential causes. Counts cover the full run. Solver output remains authoritative."""
        if not math.isfinite(jump) or jump <= 0:
            raise ValueError('Use a positive finite threshold')
        issues = inspect_inputs(api.workspace.model(), run, jump, comprehensive=True)
        confirmed_codes = {'bounds', 'timeslices', 'fraction', 'demand_profile'}
        classified = []
        for issue in issues:
            row = dict(issue)
            row['severity'] = 'confirmed' if issue['code'] in confirmed_codes else 'potential'
            classified.append(row)
        from job_store import bounded_page
        result = bounded_page(api, classified, offset, limit, include_text=True)
        confirmed = sum(issue['severity'] == 'confirmed' for issue in classified)
        result.update({
            'confirmed_count': confirmed, 'potential_count': len(classified) - confirmed,
            'confirmed': [issue for issue in result['items'] if issue['severity'] == 'confirmed'],
            'potential': [issue for issue in result['items'] if issue['severity'] == 'potential'],
            'solver_limitations': [{
                'code': 'solver_limit', 'severity': 'solver_limit',
                'message': 'Diagnostics identify input conflicts and anomalies; they do not prove infeasibility. Run validate and solve and treat the solver report as authoritative.',
                'tool': 'solve',
            }],
        })
        return result
