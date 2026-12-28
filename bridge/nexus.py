"""Explicit annual CLEWs mappings and composable scenario layers."""
import math
from secrets import token_hex
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from analysis_tools import active, series
from analytics import entity_maps, is_number, normalize_filters, result_unit, selected_years
from job_store import bounded_page
from workspace import desktop_name, grid_files, read, write


class Account(BaseModel, extra='forbid'):
    name: str = Field(min_length=1, max_length=80)
    variable: Literal['PBT_y','UBT_y','ITNC','ITTC','ATE','TATABM','TCA','D']
    filters: dict[str, str | int]
    unit: str = Field(min_length=1, max_length=80)


def annual_values(model, run, account, years):
    dimension = {'ATE':'Emi', 'TCA':'Tech', 'TATABM':'Tech'}.get(account.variable, 'Comm')
    filters = normalize_filters(model, account.filters)
    if dimension not in filters:
        raise ValueError(f'{account.name}: specify a single {dimension} to define this account')
    unit = result_unit(model, entity_maps(model), account.variable, {dimension: next(iter(filters[dimension]))})
    if unit != account.unit:
        raise ValueError(f'{account.name}: model unit is {unit}')
    amounts = {str(y): [] for y in years}
    for (_, column), value in series(model, run, account.variable, filters=account.filters).items():
        if column in amounts:
            if not is_number(value):
                raise ValueError(f'{account.name}: missing value for {run}, {column}')
            amounts[column].append(value)
    for column, values in amounts.items():
        if not values:
            raise ValueError(f'{account.name}: no matching observations for {run}, {column}')
    return {int(y): math.fsum(values) for y, values in amounts.items()}


def branch(api, name, order, revision):
    source = api.workspace.model(revision)
    desktop_name(name)
    if name.casefold() in {r.casefold() for r in source.runs} or any(s['Scenario'] == name for s in source.scenarios.values()):
        raise ValueError('Choose an unused scenario and run name')
    sid = 'SC_' + token_hex(5)
    scenario = dict(Scenario=name, ScenarioId=sid, Desc='', Active=True)
    with api.workspace.stage(revision) as model:
        model.config['osy-scenarios'].append(scenario)
        for info in model.runs.values():
            info['Scenarios'].append(dict(scenario, Active=False))
        for group, params in api.workspace.catalogs['Parameters'].items():
            if params:
                path = model.path / (group+'.json')
                tables = read(path)
                for table in tables.values():
                    table[sid] = [{k:v if k.endswith('Id') else None for k,v in row.items()} for row in table['SC_0']]
                write(path, tables)
        selected = order + [sid]
        layers = dict(model.scenarios, **{sid:scenario})
        all_ids = selected + [k for k in layers if k not in selected]
        model.runs[name] = dict(Case=name, CaseId='CS_'+token_hex(5), Desc='',
                                Scenarios=[dict(layers[k],Active=k in selected) for k in all_ids])
        model.invalidate(name)
    return dict(run=name, scenario_id=sid, active=selected)


def register(api):
    ws = api.workspace

    @api.tool
    def branch_scenario(source_run: str, name: str, expected_revision: str) -> api.Result:
        """Create a named run inheriting the source's live scenario order plus a new blank override. Parent layers remain shared."""
        return branch(api, name, active(ws.model(expected_revision), source_run), expected_revision)

    @api.tool
    def merge_scenarios(left: str, right: str, name: str, expected_revision: str,
                        prefer: Literal['left','right'] | None = None, apply: bool = False) -> api.Result:
        """Preview sibling runs with the same parent layers. Apply creates a new run inheriting both branches; explicitly choose precedence for overlapping overrides."""
        model = ws.model(expected_revision)
        a,b = active(model,left), active(model,right)
        if len(a)<2 or a[:-1] != b[:-1] or a[-1]==b[-1]:
            raise ValueError('Choose distinct sibling runs with identical parent layers')
        conflicts = []
        for path in grid_files(model.path):
            for key, table in read(path).items():
                for index,(x,y) in enumerate(zip(table[a[-1]], table[b[-1]], strict=True)):
                    if x.keys()!=y.keys() or any(x[k]!=y[k] for k in x if k.endswith('Id')):
                        raise ValueError('Branch grid dimensions differ')
                    for col in api.editable(x):
                        if None not in (x[col],y[col]) and x[col]!=y[col]:
                            conflicts.append(dict(parameter=key,row=index,column=col,left=x[col],right=y[col]))
        result = dict(run=name, conflicts=len(conflicts), sample=conflicts[:50], applied=apply, prefer=prefer)
        if apply:
            if conflicts and not prefer:
                raise ValueError('Conflicting overrides: review preview and choose prefer=left or right')
            order = b+[a[-1]] if prefer=='left' else a+[b[-1]]
            result.update(branch(api,name,order,expected_revision))
        return result

    @api.tool
    def nexus_analysis(runs: Annotated[list[str], Field(min_length=1,max_length=25)],
                       accounts: Annotated[list[Account], Field(min_length=1,max_length=24)],
                       years: list[int] | None = None, denominator: str | None = None,
                       offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Map annual CLEWs accounts to a single Comm, Emi (ATE) or Tech (TCA, TATABM). Compare with the first run. Optional intensities divide by a named account."""
        model = ws.model()
        units = {a.name:a.unit for a in accounts}
        if len(units)!=len(accounts) or len(set(runs))!=len(runs) or (denominator is not None and denominator not in units):
            raise ValueError('Use distinct accounts and runs, and a known denominator')
        selected = selected_years(model, years=years)
        if len(selected)!=len(set(selected)):
            raise ValueError('Choose distinct years')
        rows, baseline = [], {}
        for run in runs:
            status = model.result_status(run)
            totals = {a.name: annual_values(model, run, a, selected) for a in accounts}
            for year in selected:
                values = {name: table[year] for name, table in totals.items()}
                ref = baseline.setdefault(year,values)
                divisor = values.get(denominator)
                ratios = {k:v/divisor if divisor else None for k,v in values.items() if k!=denominator} if denominator else {}
                rows.append(dict(run=run, year=year, result_status=status, values=values, intensities=ratios,
                                 changes={k:v-ref[k] for k,v in values.items()}))
        return dict(bounded_page(api, rows, offset, limit), units=units, denominator=denominator, baseline=runs[0],
                    intensity_units={k:f'{unit}/{units[denominator]}' for k,unit in units.items() if k!=denominator} if denominator else {})
