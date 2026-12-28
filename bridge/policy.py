"""Run-level quality checks and reviewable annual policies for the bundled formulation."""
import math
import time
from collections import Counter
from secrets import token_hex
from typing import Annotated, Literal, get_args

from pydantic import Field, StrictInt

from analysis_tools import active, effective, inspect_inputs
from analytics import is_number
from authoring import identity, require
from history import now
from intelligence import dimensions_of, parameter_catalog
from sources import grid_unit
from workspace import read, write


Category = Literal['gaps', 'defaults', 'assumptions', 'units', 'provenance', 'connectivity', 'diagnostics']
Kind = Literal['carbon_price', 'emissions_cap', 'capacity_min', 'capacity_max', 'new_capacity_min',
               'new_capacity_max', 'phaseout', 'demand', 'fuel_price', 'efficiency', 'renewable_share']
Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]
Annual = Annotated[dict[str, Number], Field(min_length=1, max_length=250)]
AUDIT = 'policy_history.json'
PARAMETERS = {'carbon_price': 'EP', 'emissions_cap': 'AEL', 'capacity_min': 'TAMinC',
              'capacity_max': 'TAMaxC', 'new_capacity_min': 'TAMinCI', 'new_capacity_max': 'TAMaxCI',
              'phaseout': 'TAU', 'fuel_price': 'VC', 'efficiency': 'IAR', 'renewable_share': 'CAM'}


def records(model, file=AUDIT):
    path = model.path / file
    return read(path) if path.is_file() else []


def quality_rows(config, group, table):
    # These scalar grids pivot entity IDs into columns, including per-tech discount rates.
    pivots = {'RT': ('osy-tech', 'TechId'), 'RE': ('osy-emis', 'EmisId'), 'RS': ('osy-stg', 'StgId')}
    if group in pivots:
        section, key = pivots[group]
        row = table.get((), {})
        for item in config[section]:
            column = item[key]
            yield {key: column}, {column: row.get(column)}
    else:
        for ids, values in table.items():
            yield dict(ids), values


def quality(api, model, run):
    order = active(model, run)
    if not order:
        raise ValueError('Run has no active scenarios')
    data = effective(model, run)
    config = model.config
    years = config['osy-years']
    findings = []

    def add(category, code, message, severity='warning', **details):
        findings.append(dict(category=category, code=code, severity=severity, message=message, **details))

    for section, key, fields in [('tech', 'TechId', ('CapUnitId', 'ActUnitId')), ('comm', 'CommId', ('UnitId',)),
                                 ('stg', 'StgId', ('UnitId',)), ('emis', 'EmisId', ('UnitId',))]:
        for item in config.get('osy-' + section, []):
            for field in fields:
                if not (item.get(field) or '').strip():
                    add('units', 'missing_unit', 'Declare this unit before comparing or importing values.',
                        'error', dimensions={key: item[key]}, field=field)
    if not (config.get('osy-currency') or '').strip():
        add('units', 'missing_unit', 'Declare a currency for model costs.', 'error', field='osy-currency')
    for key in ('osy-comm', 'osy-tech'):
        if not config.get(key):
            add('gaps', 'empty_set', 'Define members before solving.', 'error', section=key)

    connections = {'disconnected', 'missing_link', 'commodity', 'unsupplied', 'storage_link', 'constraint', 'no_positive_output'}
    errors = {'bounds', 'fraction', 'missing', 'timeslices', 'lifetime', 'missing_link', 'unsupplied', 'demand_profile', 'no_positive_output'}
    try:
        issues = inspect_inputs(model, run, jump=1.0, comprehensive=True)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        add('diagnostics', 'incomplete', 'Malformed data interrupted comprehensive diagnostics.',
            'error', reason=str(exc)[:150])
        issues = []
    for issue in issues:
        code = issue['code']
        if code == 'missing':  # Also detect absent year keys below.
            continue
        category = ('connectivity' if code in connections else 'gaps' if code == 'missing_year' else
                    'units' if code == 'ratio' else 'diagnostics')
        add(category, severity='error' if code in errors else 'warning', **issue)

    for group, entry in parameter_catalog(api):
        param = entry['id']
        default = entry.get('default')
        annual = 'y' in entry.get('setrelation', [])
        for dims, values in quality_rows(config, group, data.get(param, {})):
            info = dict(parameter=param, dimensions=dims)
            columns = years if annual else list(values) or ['value']
            missing = [c for c in columns if not is_number(values.get(c))]
            if missing:
                add('gaps', 'missing', 'Supply finite values in the base or an active scenario.', 'error',
                    column=missing[0], missing_count=len(missing), **info)
            at_default = [c for c in columns if default is not None and values.get(c) == default]
            if at_default:
                add('defaults', 'catalog_default', 'Effective values match the catalog default; confirm intent.',
                    'info', default=default, matching=len(at_default), checked=len(columns), column=at_default[0], **info)
            if param in ('DR', 'DRI') and not missing:
                add('assumptions', 'discount_rate', 'Confirm the discount rate and financial basis.', 'info',
                    value=values[columns[0]], unit='fraction', **info)
            if param in ('OL', 'CAU') and at_default:
                add('assumptions', 'lifetime' if param == 'OL' else 'conversion',
                    'Check the one-year lifetime.' if param == 'OL' else 'Check activity per unit of capacity.',
                    value=default, **info)
            if annual and param in ('AAD', 'SAD', 'VC', 'CC', 'EP') and not missing and len(years) > 1:
                value = values[years[0]]
                if value and value != default and all(values[y] == value for y in years):
                    add('assumptions', 'flat_series', 'Confirm this constant value across the horizon.',
                        'info', value=value, **info)

    imports = records(model, 'provenance.json')
    if not imports:
        add('provenance', 'no_imports', 'No bridge import records. Document input sources and uncertainty.')
    for entry in imports:
        source = entry.get('source') or {}
        info = dict(parameter=entry.get('parameter'), scenario=entry.get('scenario'), dimensions=entry.get('dimensions', {}))
        if not (source.get('citation') or source.get('url')) or not source.get('uncertainty'):
            add('provenance', 'incomplete_source', 'Review citation and uncertainty in provenance.', **info)
        if entry.get('scenario') in order:
            values = data.get(info['parameter'], {}).get(identity(info['dimensions']), {})
            differences = sum(values.get(c['column']) != c['value'] for c in entry.get('changes', []))
            if differences:
                add('provenance', 'import_difference', 'Effective values differ from this import. Check edits and overrides.',
                    count=differences, **info)
    policies = records(model)
    for policy in policies:
        if policy['scenario'] in order:
            add('provenance', 'policy_record', 'Review the recorded justification in policy_history.', 'info',
                policy_id=policy['policy_id'], kind=policy['kind'], scenario=policy['scenario'])
    findings.sort(key=lambda f: (['error', 'warning', 'info'].index(f['severity']), f['category'], f['code'],
                                 str(f.get('dimensions', {})), f.get('column', '')))
    return findings, dict(active=order, imports=len(imports), policy_records=len(policies))


def annual_values(years, points, interpolation, kind):
    if set(points) - set(years) or any(v < 0 for v in points.values()):
        raise ValueError('Use model years and non-negative values')
    keys = sorted(points, key=int)
    values = dict(points)
    for left, right in zip(keys, keys[1:]):
        if interpolation == 'exact':
            continue
        for year in years:
            if int(left) < int(year) < int(right):
                progress = (int(year) - int(left)) / (int(right) - int(left)) if interpolation == 'linear' else 0
                values[year] = points[left] + progress * (points[right] - points[left])
    if kind == 'phaseout':
        if points[keys[-1]] != 0 or any(points[a] < points[b] for a, b in zip(keys, keys[1:])):
            raise ValueError('Phaseout needs a non-increasing activity ceiling ending at zero')
        first_zero = next(y for y in keys if points[y] == 0)
        values.update({y: 0 for y in years if int(y) >= int(first_zero)})
    if kind in ('efficiency', 'renewable_share') and max(values.values()) > 1:
        raise ValueError('Expected fractions at most one')
    return {y: values[y] for y in years if y in values}


def check_unit(given, expected):
    if not expected or not expected.strip() or given != expected:
        raise ValueError(f'Use the exact model unit: {expected!r}')


def output_ratios(api, model, technologies, commodity, years, mode=None):
    """A fixed CAM coefficient cannot track different output ratios between modes or scenarios."""
    _, scenarios, _ = api.grid(model, 'OAR', 'SC_0')
    modes = [mode] if mode else range(1, int(model.config['osy-mo']) + 1)
    expected = {(t, m) for t in technologies for m in modes}
    ratios = {t: {} for t in technologies}
    for sid, rows in scenarios.items():
        seen = set()
        for row in rows:
            pair = row['TechId'], row['MoId']
            if row['CommId'] != commodity or pair not in expected:
                continue
            if pair in seen:
                raise ValueError('Ambiguous output ratio')
            seen.add(pair)
            for year in years:
                value = row[year]
                if value is None and sid != 'SC_0':
                    continue
                if not is_number(value) or value <= 0 or ratios[pair[0]].setdefault(year, value) != value:
                    raise ValueError('Need positive OARs consistent across selected modes and scenarios')
        if seen != expected:
            raise ValueError('Missing output ratio for a selected technology, commodity or mode')
    return ratios


def renewable_targets(api, model, target, values):
    cid = target['constraint_id']
    group = require(model.config, 'constraints', 'Con', cid)
    members = group['CM']
    green = set(target['renewable_technologies'])
    if (str(group['Tag']) != '0' or len(set(members)) != len(members) or not green < set(members)
            or not green or len(green) != len(target['renewable_technologies'])):
        raise ValueError('Use a dedicated inequality with a distinct, nonempty proper subset of renewable TechIds')
    commodity = target['commodity_id']
    for tech in members:
        row = require(model.config, 'tech', 'Tech', tech)
        if commodity not in row['OAR'] or not row.get('ActUnitId', '').strip():
            raise ValueError('Every member must declare an activity unit and produce this commodity')
    ratios = output_ratios(api, model, members, commodity, values)
    for parameter in ('UCC', 'CCM', 'CNCM', 'CAM'):
        _, scenarios, _ = api.grid(model, parameter, 'SC_0')
        for sid, rows in scenarios.items():
            selected = [r for r in rows if r['ConId'] == cid]
            expected = [None] if parameter == 'UCC' else sorted(members)
            if sorted(r.get('TechId') for r in selected) != expected:
                raise ValueError('Inconsistent constraint membership')
            if parameter == 'CAM':
                # Never repurpose an arbitrary activity constraint. A prior share has one
                # common implied target after undoing the OAR and renewable adjustment.
                for year in values:
                    if all(r[year] in (None, 0) for r in selected):
                        continue
                    if any(not is_number(r[year]) for r in selected):
                        raise ValueError('Use a dedicated inequality without partial CAM overrides')
                    shares = [r[year] / ratios[r['TechId']][year] + int(r['TechId'] in green) for r in selected]
                    if not 0 <= shares[0] <= 1 or not all(math.isclose(v, shares[0], abs_tol=1e-10) for v in shares):
                        raise ValueError('CAM already represents another constraint. Use a dedicated inequality')
            elif any(r[y] != 0 and (sid == 'SC_0' or r[y] is not None) for r in selected for y in values):
                raise ValueError('Dedicated inequality requires zero UCC, CCM and CNCM')
    # share * total production - renewable production <= 0 (UDC1).
    return [(dict(ConId=cid, TechId=t), {y: (v - int(t in green)) * ratios[t][y] for y, v in values.items()})
            for t in members]


def targets(api, model, kind, unit, target, values):
    config = model.config
    parameter = PARAMETERS.get(kind, target.get('demand_parameter'))
    required = {'carbon_price': {'emission_id'}, 'emissions_cap': {'emission_id'},
                'demand': {'commodity_id', 'demand_parameter'},
                'renewable_share': {'constraint_id', 'renewable_technologies', 'commodity_id'},
                'fuel_price': {'technology_id', 'commodity_id', 'mode_id'},
                'efficiency': {'technology_id', 'commodity_id', 'mode_id'}}.get(kind, {'technology_id'})
    if target.keys() != required:
        raise ValueError(f"{kind} requires exactly: {', '.join(sorted(required))}")
    if 'commodity_id' in target:
        commodity = require(config, 'comm', 'Comm', target['commodity_id'])
        if not commodity.get('UnitId', '').strip():
            raise ValueError('Missing commodity unit')
    if kind == 'renewable_share':
        check_unit(unit, 'fraction')
        return parameter, renewable_targets(api, model, target, values)
    if 'emission_id' in target:
        emission = require(config, 'emis', 'Emis', target['emission_id'])
        if not emission.get('UnitId', '').strip():
            raise ValueError('Missing emission unit')
        dims = dict(EmisId=target['emission_id'])
    elif kind == 'demand':
        if parameter == 'SAD' and commodity.get('BalanceLevel') == 'An':
            raise ValueError('Use AAD for annual commodities')
        dims = dict(CommId=commodity['CommId'])
    else:
        tech = require(config, 'tech', 'Tech', target['technology_id'])
        dims = dict(TechId=tech['TechId'])
    if kind in ('fuel_price', 'efficiency'):
        mode = target['mode_id']
        if not 1 <= mode <= int(config['osy-mo']) or len(tech['OAR']) != 1:
            raise ValueError('Choose a valid mode and single-output technology')
        dims['MoId'] = mode
        output = require(config, 'comm', 'Comm', tech['OAR'][0])
        if not commodity['UnitId'] == output['UnitId'] == tech['ActUnitId']:
            raise ValueError('Require matching commodity and activity units')
        ratios = output_ratios(api, model, [tech['TechId']], output['CommId'], values, mode)[tech['TechId']]
        if kind == 'efficiency':
            check_unit(unit, 'fraction')
            if tech['IAR'] != [commodity['CommId']] or min(values.values()) <= 0:
                raise ValueError('Require a single input and positive output/input efficiency')
            dims['CommId'] = commodity['CommId']
            return parameter, [(dims, {y: ratios[y] / v for y, v in values.items()})]
        if tech['IAR'] or output != commodity or any(v != 1 for v in ratios.values()):
            raise ValueError('Fuel price replaces VC only for direct supply with no inputs and unit output ratio')
    if kind in ('fuel_price', 'carbon_price') and not config.get('osy-currency', '').strip():
        raise ValueError('Missing model currency')
    rule = next(entry['unitRule'] for _, entry in parameter_catalog(api) if entry['id'] == parameter)
    check_unit(unit, grid_unit(config, dims, rule))
    return parameter, [(dims, values)]


def plan(api, model, parameter, scenario, updates):
    _, scenarios, rows = api.grid(model, parameter, scenario)
    orders = {run: active(model, run) for run in model.runs}
    affected = Counter()
    shadowed = Counter()
    changes = []
    index = {identity(row): i for i, row in enumerate(rows)}
    if len(index) != len(rows):
        raise ValueError('Ambiguous target dimensions')
    for dims, values in updates:
        key = identity(dims)
        i = index.get(key)
        if i is None or any(i >= len(grid) or identity(grid[i]) != key for grid in scenarios.values()):
            raise ValueError('Missing or misaligned scenario rows. Inspect this parameter first')
        for year, value in values.items():
            if not is_number(value) or any(year not in grid[i] for grid in scenarios.values()):
                raise ValueError('Missing year or non-finite policy value')
            before = rows[i][year]
            if parameter == 'CAM' and any(
                scenarios[s][i][year] not in (None, value)
                for order in orders.values() if scenario in order for s in order[order.index(scenario) + 1:]
            ):
                raise ValueError('A later scenario overrides renewable coefficients; use a dedicated inequality')
            if before == value:
                continue
            changes.append(dict(parameter=parameter, scenario=scenario, dimensions=dims, row=i,
                                column=year, before=before, after=value))
            for run, order in orders.items():
                if scenario not in order:
                    continue
                supplier = next((s for s in reversed(order) if scenarios[s][i][year] is not None), None)
                if supplier and order.index(supplier) > order.index(scenario):
                    shadowed[run] += 1
                elif not supplier or scenarios[supplier][i][year] != value:
                    affected[run] += 1
    if not changes:
        raise ValueError('Policy would not change any raw cells')
    warnings = []
    if not affected:
        warnings.append('No current run changes. Check scenario activation, inherited values and override order.')
    if shadowed:
        warnings.append('Later scenarios override some edited cells. Review shadowed_cells per run.')
    if parameter == 'SAD':
        warnings.append('Confirm the demand profile sums to one for each target year.')
    if parameter in ('EP', 'AEL'):
        warnings.append('Check the emission account and activity ratios. The policy does not create emission links.')
    if parameter == 'CAM':
        warnings.append('Share applies only to member output. Zero output satisfies the inequality.')
    return dict(changes=changes, affected=len(changes), affected_runs=sorted(affected),
                effective_changes=dict(affected), shadowed_cells=dict(shadowed), warnings=warnings)


def register(api):
    ws = api.workspace

    @api.tool
    def assess_model_quality(run: str, category: Category | None = None, offset: api.Offset = 0,
                             limit: api.Limit = 25) -> api.Result:
        """Page run-specific quality findings. Counts cover all categories. Default matches are review prompts;
        they do not establish source or intent. Run validate separately for the desktop checks."""
        findings, summary = quality(api, ws.model(), run)
        counts = Counter(dict.fromkeys(get_args(Category), 0))
        counts.update(f['category'] for f in findings)
        selected = [f for f in findings if category is None or f['category'] == category]
        return dict(api.page(selected, offset, limit), run=run, counts=dict(counts), **summary)

    @api.tool
    def preview_policy(kind: Kind, scenario: str, unit: str, trajectory: Annual, expected_revision: str,
                       interpolation: Literal['linear', 'step', 'exact'] = 'linear', emission_id: str | None = None,
                       technology_id: str | None = None, commodity_id: str | None = None, mode_id: StrictInt | None = None,
                       demand_parameter: Literal['SAD', 'AAD'] | None = None, constraint_id: str | None = None,
                       renewable_technologies: list[str] | None = None) -> api.Result:
        """Stage annual {year: value} inputs using exact IDs and model units. Prices use million currency/unit.
        Carbon/cap: EmisId. Capacity/phaseout: TechId (phaseout sets an activity cap through zero and beyond).
        Demand: CommId + demand_parameter. Fuel price (replaces supply VC) / efficiency (output/input fraction):
        TechId + CommId + mode_id. Renewable share: fraction of CommId output among dedicated inequality ConId
        members; supply renewable_technologies as TechIds. Review policy_changes before apply_policy."""
        model = ws.model(expected_revision)
        if scenario not in model.scenarios or len(ws.pending) >= 100:
            raise ValueError('Unknown scenario ID or too many pending previews')
        target = dict(emission_id=emission_id, technology_id=technology_id, commodity_id=commodity_id,
                      mode_id=mode_id, demand_parameter=demand_parameter, constraint_id=constraint_id,
                      renewable_technologies=renewable_technologies)
        target = {k: v for k, v in target.items() if v is not None}
        values = annual_values(model.config['osy-years'], trajectory, interpolation, kind)
        parameter, updates = targets(api, model, kind, unit, target, values)
        details = plan(api, model, parameter, scenario, updates)
        policy_id = token_hex(12)
        details.update(policy_id=policy_id, kind=kind, scenario=scenario, target=target, parameter=parameter,
                       unit=unit, trajectory=trajectory, interpolation=interpolation, previous_revision=expected_revision)
        ws.pending[policy_id] = ('policy', details, time.monotonic())
        return dict(details, changes=details['changes'][:25], preview_truncated=details['affected'] > 25)

    @api.tool
    def apply_policy(policy_id: str, expected_revision: str, justification: api.Description) -> api.Result:
        """Apply exactly the reviewed preview, record justification and invalidate changed runs. Does not solve."""
        ws.model(expected_revision)
        pending = ws.pending.get(policy_id)
        if not pending or pending[0] != 'policy' or pending[1]['previous_revision'] != expected_revision:
            raise ValueError('Unknown or stale policy. Preview again')
        if not justification.strip():
            raise ValueError('Provide a policy justification')
        details = pending[1]
        with ws.stage(expected_revision, omit_runs=details['affected_runs']) as model:
            parameter = details['parameter']
            filename, scenarios, rows = api.grid(model, parameter, details['scenario'])
            for cell in details['changes']:
                row = rows[cell['row']]
                if dimensions_of(row) != cell['dimensions'] or row[cell['column']] != cell['before']:
                    raise ValueError('Target changed since preview')
                row[cell['column']] = cell['after']
            tables = read(model.path / filename)
            tables[parameter] = scenarios
            write(model.path / filename, tables)
            audit = records(model)
            audit.append(dict(details, applied_at=now(), justification=justification.strip()))
            write(model.path / AUDIT, audit)
            model.invalidate_runs(details['affected_runs'])
        return dict(policy_id=policy_id, changed=True, updated=details['affected'], affected_runs=details['affected_runs'])

    @api.tool
    def policy_history(offset: api.Offset = 0, limit: api.Limit = 5) -> api.Result:
        """Page applied policies newest first, including trajectories, targets, runs and justifications."""
        rows = records(ws.model())[::-1]
        page = api.page(rows, offset, limit)
        for entry in page['items']:
            entry.pop('changes')
        return page

    @api.tool
    def policy_changes(policy_id: str, offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Page exact before/after grid cells by pending preview or applied policy ID."""
        model = ws.model()
        pending = ws.pending.get(policy_id)
        if pending and pending[0] == 'policy':
            return dict(api.page(pending[1]['changes'], offset, limit), applied=False)
        for entry in records(model):
            if entry['policy_id'] == policy_id:
                return dict(api.page(entry['changes'], offset, limit), applied=True)
        raise ValueError('Unknown policy ID')

    @api.tool
    def historical_calibration(run: str, variable: Literal['TCA', 'NC', 'PBT_y', 'UBT_y', 'ATE'], technology_id: str,
                               unit: str, observations: Annual, commodity_id: str | None = None,
                               emission_id: str | None = None, mode_id: StrictInt | None = None,
                               offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Compare a saved annual result series to supplied observations in the same units. Use TechId, plus
        CommId and mode_id for production/use or EmisId for emissions. Missing results are never assumed zero."""
        model = ws.model()
        tech = require(model.config, 'tech', 'Tech', technology_id)
        filters = {'Tech': tech['Tech']}
        expected = tech['CapUnitId']
        flows = variable in ('PBT_y', 'UBT_y')
        if ((commodity_id is not None) != flows or (mode_id is not None) != flows or
                (emission_id is not None) != (variable == 'ATE')):
            raise ValueError('Supply the exact dimensions of the requested series')
        if flows:
            comm = require(model.config, 'comm', 'Comm', commodity_id)
            filters.update(Comm=comm['Comm'], MoId=mode_id)
            expected = comm['UnitId']
        elif variable == 'ATE':
            emission = require(model.config, 'emis', 'Emis', emission_id)
            filters.update(Emi=emission['Emis'])
            expected = emission['UnitId']
        check_unit(unit, expected)
        rows = [row for row in model.result(run, variable) if all(row.get(k) == v for k, v in filters.items())]
        if len(rows) != 1 or any(len(y) != 4 or not y.isdecimal() for y in observations):
            raise ValueError('Expected one matching result series and four-digit years')
        pairs, missing, percentages = [], [], []
        for year, observed in sorted(observations.items()):
            modeled = rows[0].get(year)
            if not is_number(modeled):
                missing.append(year)
                continue
            error = modeled - observed
            if observed:
                percentages.append(abs(error / observed) * 100)
            pairs.append(dict(year=year, modeled=modeled, observed=observed, error=error))
        errors = [pair['error'] for pair in pairs]
        n = len(errors)
        return dict(api.page(pairs, offset, limit), run=run, variable=variable, filters=filters, unit=unit,
                    matched=n, missing_years=missing, bias=sum(errors)/n if n else None,
                    mae=sum(map(abs, errors))/n if n else None, rmse=math.hypot(*errors)/math.sqrt(n) if n else None,
                    mape_percent=sum(percentages)/len(percentages) if percentages else None, mape_count=len(percentages))
