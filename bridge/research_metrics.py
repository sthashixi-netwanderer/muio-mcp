"""Full-horizon economics and sampled cost/emissions trade-offs for MUIO 5.7."""
import math
from typing import Annotated, Literal

from pydantic import BaseModel, Field, FiniteFloat

from analysis_tools import effective, series
from analytics import entity_maps, is_number, resolve_entity, result_unit, selected_years
from experiments import Metric, Study, Target, measure, preview_plan


def entities(model, section, key, names):
    items = [resolve_entity(model, section, key, name, key) for name in names]
    if len({item[key] for item in items}) != len(items):
        raise ValueError(f'Supply distinct {key} codes or IDs')
    return items


def component(model, run, variable, dimension, codes, years, filters=None):
    """Require every year for each saved series, including split vintage rows."""
    if codes is not None:
        codes = set(codes)
        if not codes:
            return dict.fromkeys(years, 0)
    cells = {}
    for (dims, column), value in series(model, run, variable, filters=filters).items():
        code = dict(dims).get(dimension)
        if codes is not None and code not in codes:
            continue
        key = (code, int(column))
        if key in cells or not is_number(value):
            raise ValueError(f'Invalid {variable} for {code} in {column}')
        cells[key] = value
    if codes is None:
        codes = {code for code, _ in cells}
        if not codes or None in codes:
            raise ValueError(f'No matching {variable} observations for {run}')
    if cells.keys() != {(code, year) for code in codes for year in years}:
        raise ValueError(f'Incomplete {variable} series for the selected scope; check saved results')
    return {year: math.fsum(cells[code, year] for code in codes) for year in years}


def cash_flows(model, run, techs, stores, discount_rate=None):
    if not (techs or stores):
        raise ValueError('Select at least one technology or storage asset')
    years = sorted(selected_years(model))
    rate = discount_rate if discount_rate is not None else effective(model, run).get('DR', {}).get((), {}).get('value')
    if not is_number(rate) or rate < 0:
        raise ValueError('Expected a nonnegative effective DR')
    codes = [t['Tech'] for t in techs]
    storage = [s['Stg'] for s in stores]
    parts = {v: component(model, run, v, 'Tech', codes, years) for v in ('CI', 'AFOC', 'AVOC', 'TEP', 'SV')}
    parts.update({v: component(model, run, v, 'Stg', storage, years) for v in ('CIS', 'SVS')})
    # SV and SVS are indexed by vintage, but realized once at horizon end.
    for v in ('SV', 'SVS'):
        parts[v] = {years[-1]: math.fsum(parts[v].values())}
    timing = {'CI': 0, 'CIS': 0, 'AFOC': 0.5, 'AVOC': 0.5, 'TEP': 0.5, 'SV': 1, 'SVS': 1}
    rows = []
    for year in years:
        row = {'year': year}
        for basis, factor in [('annual', 1), ('discounted', 1 + rate)]:
            values = {}
            for v, amounts in parts.items():
                values[v] = amounts.get(year, 0) / factor ** (year - years[0] + timing[v])
            values['net'] = math.fsum(-x if v in ('SV', 'SVS') else x for v, x in values.items())
            row[basis] = values
        rows.append(row)
    totals = {basis: {v: math.fsum(row[basis][v] for row in rows) for v in rows[0][basis]}
              for basis in ('annual', 'discounted')}
    return rows, dict(run=run, technologies=codes, storages=storage, years=years, discount_rate=rate,
                      unit=result_unit(model, None, 'CI', {}), totals=totals,
                      formula='CI + CIS + AFOC + AVOC + TEP - SV - SVS',
                      notes=['Start-year investment, midyear operations and penalties, end-of-horizon salvage.',
                             'Saved cash flows include residual fixed costs and raw capital investment. '
                             'Financing adjustments and solver constants can make OV differ.'])


def axes(model, emission):
    unit = result_unit(model, entity_maps(model), 'ATE', {'Emi': emission['Emis']})
    return dict(emission=emission['Emis'], emission_unit=unit,
                objective_unit=result_unit(model, None, 'OV', {}), years=selected_years(model),
                notes=['Minimize saved objective and full-horizon signed ATE for one inventory.',
                       'Only sampled feasible points are compared. Ties remain; small rounding differences count.',
                       'Compare like assumptions: objectives can include different penalties and omit constants.'])


def frontier(rows, key):
    feasible = [row for row in rows if 'error' not in row]
    for row in feasible:
        x, y = row['objective'], row['emissions']
        if not is_number(x) or not is_number(y):
            raise ValueError('Expected finite objective and emissions')
        row['nondominated'] = not any(other['objective'] <= x and other['emissions'] <= y and
                                      (other['objective'] < x or other['emissions'] < y) for other in feasible)
    return [row[key] for row in feasible if row['nondominated']]


Fraction = Annotated[FiniteFloat, Field(ge=0, le=1)]
Rate = Annotated[FiniteFloat, Field(ge=0)]


class Financing(BaseModel, extra='forbid'):
    debt_fraction: Fraction
    debt_rate: Rate
    equity_rate: Rate
    tax_rate: Fraction = 0

    def wacc(self):
        return self.debt_rate * self.debt_fraction * (1-self.tax_rate) + self.equity_rate * (1-self.debt_fraction)


def finance(flows, rate):
    def payback(values):
        if values[0] >= 0:
            return None
        balance = 0
        for i, amount in enumerate(values):
            balance += amount
            if balance >= -1e-12:
                return i
        return None

    discounted = [x/(1+rate)**i for i,x in enumerate(flows)]
    # A conventional investment has one positive discount-factor root.
    irr = None
    if flows[0] < 0 and min(flows[1:]) >= 0 and max(flows[1:]) > 0:
        def value(factor):
            result = 0
            for amount in reversed(flows):
                result = result * factor + amount
            return result
        low, high = 0., 1.
        while value(high) < 0 and high < 1e12:
            high *= 2
        if value(high) >= 0:
            for _ in range(120):
                mid = (low+high)/2
                if value(mid) < 0:
                    low = mid
                else:
                    high = mid
            irr = 1/high - 1
    return dict(discount_rate=rate, discounted=discounted, npv=math.fsum(discounted), irr=irr,
                payback_period=payback(flows), discounted_payback_period=payback(discounted),
                assumptions=['Period zero is today; net receipts are positive. Payback uses whole periods.',
                             'IRR is reported only for a conventional investment with a bracketed root.'])


def purchases(model, run, techs, prices, result):
    details = []
    for product, price in zip(entities(model, 'osy-comm', 'Comm', prices), prices.values()):
        selected = {t['Tech'] for t in techs if product['CommId'] in t['IAR']}
        if not selected:
            raise ValueError(f"No selected input link for {product['Comm']}")
        if any(product['CommId'] in t['OAR'] for t in techs) and not result['storages']:
            raise ValueError('Input also produced inside this boundary. Select external purchases only.')
        years = result['years']
        if isinstance(price, dict) and set(price) != set(map(str, years)):
            raise ValueError('Supply a constant input price or one price per model year')
        costs, amounts = [], []
        for (dims, column), value in series(model, run, 'UBT_y', filters={'Comm': product['Comm']}).items():
            if dict(dims)['Tech'] not in selected:
                continue
            if not is_number(value) or value < 0 or int(column) not in years:
                raise ValueError('Invalid annual input; check UBT_y')
            unit_price = price[column] if isinstance(price, dict) else price
            costs.append(value * unit_price / (1+result['discount_rate'])**(int(column)-years[0]+.5))
            amounts.append(value)
        if not amounts:
            raise ValueError('No saved use for the priced input')
        details.append(dict(commodity=product['Comm'], unit=product['UnitId'], quantity=math.fsum(amounts),
                            price=price, discounted_cost=math.fsum(costs)))
    return details


def gaps(rows):
    ordered = sorted(rows, key=lambda r: r['values'][0])
    good = [r for r in rows if 'error' not in r]
    spans = {k: max(r[k] for r in good)-min(r[k] for r in good) for k in ('objective','emissions')} if good else {}
    for a,b in zip(ordered, ordered[1:]):
        lo, hi = a['values'][0], b['values'][0]
        # Resolve both the feasibility boundary and long chords on the normalized frontier.
        if 'error' in a or 'error' in b:
            weight = 1.5 if ('error' in a) != ('error' in b) else .25
        else:
            weight = 1 + math.hypot(*((a[k]-b[k])/s for k,s in spans.items() if s))
        yield (hi-lo)*weight, hi-lo, (lo+hi)/2


def knee(rows):
    points = sorted((r for r in rows if r.get('nondominated')), key=lambda r:r['emissions'])
    if len(points) < 3:
        return None
    a, b = points[0], points[-1]
    dx, dy = b['emissions']-a['emissions'], a['objective']-b['objective']
    if not dx or not dy:
        return None
    gain, trial = max(((a['objective']-p['objective'])/dy-(p['emissions']-a['emissions'])/dx, p['trial'])
                      for p in points[1:-1])
    return trial if gain > 1e-6 else None


def register(api):
    ws = api.workspace

    @api.tool(annotations=api.READ_ONLY)
    def economic_breakdown(run: str, technologies: list[str] | None = None, storages: list[str] | None = None,
                           offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Annual and discounted saved cash flows. Omit both lists for all assets; otherwise only named assets count."""
        model = ws.model()
        if technologies is None and storages is None:
            techs, stores = model.config['osy-tech'], model.config['osy-stg']
        else:
            techs = entities(model, 'osy-tech', 'Tech', technologies or [])
            stores = entities(model, 'osy-stg', 'Stg', storages or [])
        rows, result = cash_flows(model, run, techs, stores)
        return result | api.page(rows, offset, limit)

    @api.tool(annotations=api.READ_ONLY)
    def levelized_cost(run: str, indicator: Literal['LCOE', 'LCOH', 'LCOS', 'LCOF'], commodity: str,
                       technologies: list[str] | None = None, storage: str | None = None,
                       input_prices: dict[str, FiniteFloat | dict[str, FiniteFloat]] | None = None,
                       allocation_fraction: Fraction = 1, financing: Financing | None = None,
                       delivery_loss: Annotated[FiniteFloat, Field(ge=0, lt=1)] = 0,
                       subsidy_per_unit: Rate = 0) -> api.Result:
        """Discounted cost per delivered output. Optionally price external fuel or charging per model unit, allocate a coproduct fraction, and apply WACC and per-delivered-unit subsidies. Exclude purchases already in operating cost."""
        model = ws.model()
        product = resolve_entity(model, 'osy-comm', 'Comm', commodity, 'commodity')
        stores = []
        if indicator == 'LCOS':
            if not storage or technologies is not None:
                raise ValueError('LCOS requires one storage and uses its linked charge and discharge technologies')
            stores = entities(model, 'osy-stg', 'Stg', [storage])
            techs = entities(model, 'osy-tech', 'Tech', [stores[0]['TTS'], stores[0]['TFS']])
            producers = techs[1:]
        else:
            if storage is not None or not technologies:
                raise ValueError('Supply producing technologies only for LCOE, LCOH or LCOF')
            producers = techs = entities(model, 'osy-tech', 'Tech', technologies)
        if any(product['CommId'] not in t['OAR'] for t in producers):
            raise ValueError('Every selected producer must have an output link to the commodity')
        _, result = cash_flows(model, run, techs, stores, financing.wacc() if financing else None)
        codes = {t['Tech'] for t in producers}
        years = result['years']
        output = []
        for (dims, column), value in series(model, run, 'PBT_y', filters={'Comm': product['Comm']}).items():
            if dict(dims)['Tech'] in codes:
                if not is_number(value) or value < 0 or int(column) not in years:
                    raise ValueError('Invalid annual output; check PBT_y')
                output.append(value / (1 + result['discount_rate']) ** (int(column) - years[0] + 0.5))
        denominator = math.fsum(output) * (1-delivery_loss)
        inputs = purchases(model, run, techs, input_prices or {}, result)
        external = math.fsum(item['discounted_cost'] for item in inputs)
        cost = (result['totals']['discounted']['net'] + external)*allocation_fraction - subsidy_per_unit*denominator
        result.update(purchases=inputs, discounted_purchases=external, allocation_fraction=allocation_fraction,
                      delivery_loss=delivery_loss, subsidy_per_unit=subsidy_per_unit,
                      financing=financing.model_dump() if financing else None)
        result['notes'].append('Caller classifies the product and allocates costs. Only explicitly priced UBT_y inputs '
                               'are added. Check for overlap with AVOC. Sparse PBT_y omits zeros.')
        if not denominator:
            result['notes'].append('No positive saved output; the ratio is undefined.')
        unit = result_unit(model, entity_maps(model), 'PBT_y', {'Comm': product['Comm']})
        result.update(indicator=indicator, commodity=product['Comm'], output_unit=unit,
                      output_technologies=sorted(codes), ratio='discounted_cost / discounted_output',
                      cost_unit=result['unit'], unit=result['unit'] + '/' + unit,
                      discounted_cost=cost, discounted_output=denominator, value=cost / denominator if denominator else None)
        return result

    @api.tool
    def project_finance(cash_flows: Annotated[list[FiniteFloat], Field(min_length=2, max_length=250)], unit: str,
                        discount_rate: Rate | None = None, financing: Financing | None = None) -> api.Result:
        """NPV, conventional IRR and whole-period payback. Supply net cash flows from time zero and either a discount rate or WACC inputs."""
        if not unit.strip() or (discount_rate is None) == (financing is None):
            raise ValueError('Supply units and exactly one discount basis')
        rate = financing.wacc() if financing else discount_rate
        return dict(finance(cash_flows, rate), unit=unit, wacc=rate if financing else None)

    @api.tool
    def scenario_costs(runs: Annotated[list[str], Field(min_length=2, max_length=30)], emission: str) -> api.Result:
        """Compare full discounted cost components with the first run. Rank positive reductions by incremental cost per avoided unit of one inventory."""
        if len(set(runs)) != len(runs):
            raise ValueError('Choose distinct runs')
        model = ws.model()
        inventory = resolve_entity(model, 'osy-emis', 'Emis', emission, 'emission')
        rows = []
        for run in runs:
            _, details = cash_flows(model, run, model.config['osy-tech'], model.config['osy-stg'])
            costs = details['totals']['discounted']
            emissions = math.fsum(component(model, run, 'ATE', 'Tech', None, details['years'], {'Emi': inventory['Emis']}).values())
            if not rows:
                base, baseline, rate = costs, emissions, details['discount_rate']
            if rate != details['discount_rate']:
                raise ValueError('Use a common discount rate across scenarios')
            delta = {k: v-base[k] for k,v in costs.items()}
            avoided = baseline-emissions
            rows.append(dict(run=run, costs=costs, delta=delta, emissions=emissions, avoided=avoided,
                             abatement_cost=delta['net']/avoided if avoided > 0 else None))
        return dict(items=rows, unit=details['unit'], emission_unit=axes(model, inventory)['emission_unit'],
                    ranked_reductions=[r['run'] for r in sorted((r for r in rows if r['avoided'] > 0),
                                                               key=lambda r:r['abatement_cost'])],
                    note='Alternative scenarios may overlap. Do not add their reductions.')

    @api.tool
    def adaptive_pareto(run: str, emission: str, scenario: str, low: FiniteFloat, high: FiniteFloat,
                        expected_revision: str, budget: Annotated[int, Field(ge=3, le=100)] = 12,
                        tolerance: Rate = 0, preview: bool = False) -> api.Result:
        """Refine a model-period emission constraint adaptively with disposable CBC solves. Report achieved frontier, cap resolution and candidate knee."""
        if low >= high or low <= -1 <= high:
            raise ValueError('Use increasing limits excluding the disabled sentinel -1')
        model = ws.model(expected_revision)
        inventory = resolve_entity(model, 'osy-emis', 'Emis', emission, 'emission')
        target = Target(parameter='MPEL', scenario=scenario, row=0, column=inventory['EmisId'])
        metric = Metric(variable='ATE', filters={'Emi': inventory['Emis']}, aggregate='sum')
        study = Study(api, run, expected_revision, [target], metric)
        details = dict(low=low, high=high, tolerance=tolerance, budget=budget, **axes(model, inventory))
        if preview:
            return preview_plan(api, study, budget, [low]) | details
        caps = [low, high]
        while len(study.rows) < budget:
            if caps:
                cap = caps.pop(0)
            else:
                candidates = [g for g in gaps(study.rows) if g[1] > tolerance and
                              all(r['values'][0] != g[2] for r in study.rows)]
                if not candidates:
                    break
                cap = max(candidates)[2]
            achieved = study.trial([cap])
            if achieved is not None:
                study.rows[-1]['emissions'] = achieved
        ids = frontier(study.rows, 'trial')
        width = max(g[1] for g in gaps(study.rows))
        diagnostics = dict(knee_trial=knee(study.rows), max_cap_interval=width, cap_tolerance_met=width <= tolerance,
                           solves=len(study.rows), note='Cap resolution is not an optimality gap or a completeness proof.')
        return study.finish('Adaptive emission cap frontier', frontier=ids, diagnostics=diagnostics, **details)

    @api.tool(annotations=api.READ_ONLY)
    def pareto_frontier(runs: Annotated[list[str], Field(min_length=2, max_length=100)], emission: str) -> api.Result:
        """Flag nondominated solved runs, minimizing OV and cumulative ATE for one emission code or ID."""
        if len(set(runs)) != len(runs):
            raise ValueError('Choose distinct runs')
        model = ws.model()
        inventory = resolve_entity(model, 'osy-emis', 'Emis', emission, 'emission')
        details = axes(model, inventory)
        rows = []
        for run in runs:
            annual = component(model, run, 'ATE', 'Tech', None, details['years'], {'Emi': inventory['Emis']})
            rows.append(dict(run=run, objective=measure(model, run, Metric()), emissions=math.fsum(annual.values())))
        return dict(items=rows, frontier=frontier(rows, 'run'), **details)

    @api.tool
    def pareto_sweep(run: str, emission: str, scenario: str,
                     caps: Annotated[list[FiniteFloat], Field(min_length=2, max_length=100)],
                     expected_revision: str, preview: bool = False) -> api.Result:
        """Sweep model-period emission limits (MPEL) on disposable CBC copies. Save achieved cost/emissions and frontier by trial ID."""
        if -1 in caps or len(set(caps)) != len(caps):
            raise ValueError('Supply distinct caps; -1 disables the constraint')
        model = ws.model(expected_revision)
        inventory = resolve_entity(model, 'osy-emis', 'Emis', emission, 'emission')
        target = Target(parameter='MPEL', scenario=scenario, row=0, column=inventory['EmisId'])
        metric = Metric(variable='ATE', filters={'Emi': inventory['Emis']}, aggregate='sum')
        study = Study(api, run, expected_revision, [target], metric)
        details = dict(caps=caps, **axes(model, inventory))
        if preview:
            return preview_plan(api, study, len(caps), [caps[0]]) | details
        for cap in caps:
            emissions = study.trial([cap])
            if emissions is not None:
                study.rows[-1]['emissions'] = emissions
        return study.finish('Emission cap frontier', frontier=frontier(study.rows, 'trial'), **details)
