"""Create and extend MUIO models using the desktop's parameter templates."""
import math
import shutil
from datetime import date
from secrets import token_hex
from typing import Annotated, Literal

from pydantic import BaseModel, Field, FiniteFloat

from workspace import LOCAL, Model, desktop_name, grid_files, write, read

Code = Annotated[str, Field(pattern=r'^[A-Za-z][A-Za-z0-9_]{0,47}$')]
Unit = Annotated[str, Field(pattern=r'^[\w%./ -]{1,32}$')]
Year = Annotated[int, Field(ge=1000, le=9999)]


class Slice(BaseModel, extra='forbid'):
    code: Code
    share: float = Field(gt=0, le=1)
    season: int = Field(default=1, ge=1, le=100)
    day_type: int = Field(default=1, ge=1, le=100)
    bracket: int | None = Field(default=None, ge=1, le=100)


def times(config, slices):
    if len({s.code for s in slices}) != len(slices) or not math.isclose(sum(s.share for s in slices), 1):
        raise ValueError('Use distinct timeslice codes and shares adding to 1')
    coords = [(s.season, s.day_type, s.bracket or n) for n, s in enumerate(slices, 1)]
    if len(set(coords)) != len(coords):
        raise ValueError('Duplicate timeslice coordinates')
    for i, key in enumerate(('Se', 'Dt', 'Dtb')):
        config['osy-' + key.lower()] = [
            {key+'Id': f'{key.upper()}_{v}', key: v, 'Desc': f'{key} {v}'}
            for v in sorted({coord[i] for coord in coords})]
    existing = {s['Ts']: s['TsId'] for s in config.get('osy-ts', [])}
    config['osy-ts'] = [dict(TsId=existing.get(s.code, 'TS_' + token_hex(5)), Ts=s.code,
                             Desc=s.code, SE=f'SE_{se}', DT=f'DT_{dt}', DTB=f'DTB_{bracket}')
                        for s, (se, dt, bracket) in zip(slices, coords)]


def identity(row):
    return tuple(sorted((k, v) for k, v in row.items() if k.endswith('Id')))


def rebuild(model, *, slices=None, extend=False):
    from Classes.Case.CaseClass import Case
    # Merge defaults by dimension, since adding a link can reorder rows.
    old = {p.name: read(p) for p in grid_files(model.path)}
    Case(model.path.name, model.config).createCase()
    for path in grid_files(model.path):
        tables = read(path)
        for param, scenarios in tables.items():
            for scenario, rows in scenarios.items():
                previous = old[path.name][param][scenario]
                index = {identity(row): row for row in previous}
                if len(index) != len(previous):
                    raise ValueError(f'Ambiguous dimensions in {param}')
                for row in rows:
                    source = index.get(identity(row), {})
                    for key in row:
                        if key in source:
                            row[key] = source[key]
                        elif extend and key.isdecimal() and source:
                            row[key] = source[max(k for k in source if k.isdecimal())]
                if slices and param == 'YS':
                    for row, part in zip(rows, slices, strict=True):
                        for year in model.config['osy-years']:
                            row[year] = part.share if scenario == 'SC_0' else None
        write(path, tables)
    model.invalidate()


def require(config, section, key, identifier):
    matches = [row for row in config['osy-' + section] if row[key+'Id'] == identifier]
    if len(matches) != 1:
        raise ValueError(f'Unknown or ambiguous {key}Id')
    return matches[0]


def add(ws, revision, section, key, prefix, code, description, **fields):
    with ws.stage(revision, inputs_only=True) as model:
        entries = model.config['osy-' + section]
        if any(row[key] == code for row in entries):
            raise ValueError('Duplicate code')
        identifier = prefix + '_' + token_hex(5)
        entries.append({key: code, key+'Id': identifier, 'Desc': description, **fields})
        rebuild(model)
    return {'id': identifier, 'code': code, 'defaults_added': True}


def register(api):
    ws = api.workspace

    @api.tool
    def create_model(name: str, start_year: Year, end_year: Year, currency: Code = 'USD',
                     modes: Annotated[int, Field(ge=1, le=20)] = 1) -> api.Result:
        """Create a private 5.7 study with base SC_0, REF and an annual timeslice. Add sets before solving."""
        from Classes.Case.CaseClass import Case
        desktop_name(name)
        if ws.current or not 0 <= end_year - start_year < 250:
            raise ValueError('Close the open study first and specify 1–250 years')
        path = LOCAL / token_hex(12)
        scenario = dict(ScenarioId='SC_0', Scenario='SC_0', Desc='Base scenario', Active=True)
        config = {'osy-' + key: [] for key in ('tech', 'techGroups', 'emis', 'comm', 'stg', 'constraints', 'indicators')}
        config.update({'osy-version':'5.7', 'osy-casename':name, 'osy-desc':'', 'osy-date':date.today().isoformat(),
                       'osy-currency':currency, 'osy-mo':str(modes), 'osy-scenarios':[scenario],
                       'osy-years':[str(y) for y in range(start_year, end_year + 1)]})
        times(config, [Slice(code='ANNUAL', share=1)])
        try:
            (path / 'view').mkdir(parents=True)
            (path / 'res/REF/csv').mkdir(parents=True)
            write(path / 'genData.json', config)
            write(path / 'view/resData.json', {'osy-cases':[dict(Case='REF', CaseId='CS_0', Runtime='',
                                                          Desc='Reference case', Scenarios=[scenario])]})
            write(path / 'view/viewDefinitions.json', {'osy-views': {v['id']: [] for rows in ws.catalogs['Variables'].values() for v in rows}})
            Case(path.name, config).createCase()
            Model(path)
            ws.adopt(path)
        finally:
            if ws.current != path:
                shutil.rmtree(path, ignore_errors=True)
        return {'model': name, 'run': 'REF'}

    @api.tool
    def add_technology(code: Code, capacity_unit: Unit, activity_unit: Unit, expected_revision: str,
                       description: api.Description = '') -> api.Result:
        """Add a technology with default costs and bounds. Connect its inputs and outputs next."""
        return add(ws, expected_revision, 'tech', 'Tech', 'TEC', code, description, CapUnitId=capacity_unit,
                   ActUnitId=activity_unit, TG=[], IAR=[], OAR=[], EAR=[], ITCR=[], INCR=[])

    @api.tool
    def add_commodity(code: Code, unit: Unit, expected_revision: str, balance: Literal['Ts','Se','An']='Ts',
                      description: api.Description = '') -> api.Result:
        """Add a commodity with timeslice, seasonal or annual balance."""
        return add(ws, expected_revision, 'comm', 'Comm', 'COM', code, description, UnitId=unit, BalanceLevel=balance)

    @api.tool
    def add_emission(code: Code, unit: Unit, expected_revision: str, description: api.Description = '') -> api.Result:
        """Add an emission and its penalty and limit grids."""
        return add(ws, expected_revision, 'emis', 'Emis', 'EMI', code, description, UnitId=unit)

    @api.tool
    def connect_technology(technology: str, target: str, relation: Literal['IAR','OAR','EAR','ITCR','INCR'],
                           value: FiniteFloat, expected_revision: str) -> api.Result:
        """Link TechId to CommId or EAR EmisId. Initialize the base ratio in all years and modes."""
        with ws.stage(expected_revision, inputs_only=True) as model:
            tech = require(model.config, 'tech', 'Tech', technology)
            section, key = ('emis', 'Emis') if relation == 'EAR' else ('comm', 'Comm')
            require(model.config, section, key, target)
            if target in tech[relation]:
                raise ValueError('Existing link. Edit the parameter instead')
            tech[relation].append(target)
            rebuild(model)
            file, values, rows = api.grid(model, relation, 'SC_0')
            matches = [row for row in rows if row['TechId'] == technology and row[key+'Id'] == target]
            if not matches:
                raise ValueError('No matching generated grid')
            for row in matches:
                row.update(dict.fromkeys(model.config['osy-years'], value))
            tables = read(model.path / file)
            tables[relation] = values
            write(model.path / file, tables)
        return {'rows': len(matches)}

    @api.tool
    def add_storage(code: Code, unit: Unit, charge: str, discharge: str, expected_revision: str,
                    operation: Literal['Yearly','Daily']='Yearly', description: api.Description = '') -> api.Result:
        """Add storage with existing charge and discharge TechIds. Set TTS and TFS before solving."""
        for identifier in (charge, discharge):
            require(ws.model(expected_revision).config, 'tech', 'Tech', identifier)
        return add(ws, expected_revision, 'stg', 'Stg', 'STG', code, description,
                   UnitId=unit, Operation=operation, TTS=charge, TFS=discharge)

    @api.tool
    def add_constraint(code: Code, technologies: list[str], expected_revision: str,
                       tag: Literal[0,1] = 0, description: api.Description = '') -> api.Result:
        """Add a custom constraint with member TechIds. Set its UCC and CAM, CCM or CNCM coefficients."""
        if not technologies or len(set(technologies)) != len(technologies):
            raise ValueError('Supply distinct technologies')
        for identifier in technologies:
            require(ws.model(expected_revision).config, 'tech', 'Tech', identifier)
        return add(ws, expected_revision, 'constraints', 'Con', 'CO', code, description, Tag=tag, CM=technologies)

    @api.tool
    def extend_years(end_year: Year, expected_revision: str) -> api.Result:
        """Extend a model through end_year, carrying forward the last year's values and overrides."""
        with ws.stage(expected_revision, inputs_only=True) as model:
            years = model.config['osy-years']
            if end_year <= int(years[-1]) or end_year - int(years[0]) >= 250:
                raise ValueError('Choose a later end year within 250 years of the start')
            years.extend(str(y) for y in range(int(years[-1])+1, end_year+1))
            rebuild(model, extend=True)
        return {'end_year': end_year}

    @api.tool
    def configure_timeslices(slices: Annotated[list[Slice], Field(min_length=1, max_length=200)],
                             expected_revision: str) -> api.Result:
        """Replace time sets and YearSplit, resetting overrides. Removed slices lose their data. Checkpoint first."""
        with ws.stage(expected_revision, inputs_only=True) as model:
            times(model.config, slices)
            rebuild(model, slices=slices)
        return {'timeslices': len(slices), 'review': ['DS', 'DIDT', 'SDP', 'CF', 'OP']}
