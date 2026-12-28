"""Run reproducible independent CBC trials using the same path as an interactive solve."""
import math
import random
import statistics
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, FiniteFloat, model_validator

from analysis_tools import active, effective, series
from analytics import check_units, entity_maps, is_number, result_unit
import bridge_platform
from history import folder, record
from job_store import bounded_page
from workspace import read, write


class Target(BaseModel, extra='forbid'):
    parameter: str
    scenario: str
    row: int = Field(ge=0)
    column: str
    through_year: int | None = None


class RenewableShare(BaseModel, extra='forbid'):
    """Minimum renewable fraction of annual activity among the members of a dedicated inequality."""
    constraint_id: str
    renewable_technologies: list[str] = Field(min_length=1)
    scenario: str
    column: str
    through_year: int | None = None


class Metric(BaseModel, extra='forbid'):
    variable: str = 'OV'
    year: int | None = None
    filters: dict[str, str | int] | None = None
    aggregate: Literal['single','sum','mean','max','min'] = 'single'
    denominator_filters: dict[str, str | int] | None = None


class Distribution(BaseModel, extra='forbid'):
    target: Target
    low: FiniteFloat
    high: FiniteFloat
    mode: FiniteFloat | None = None
    distribution: Literal['uniform','triangular','normal','lognormal','beta','empirical'] | None = None
    mean: FiniteFloat | None = None
    sigma: FiniteFloat | None = Field(default=None, gt=0)
    alpha: FiniteFloat | None = Field(default=None, ge=.1, le=1000)
    beta: FiniteFloat | None = Field(default=None, ge=.1, le=1000)
    values: list[FiniteFloat] | None = Field(default=None, min_length=2, max_length=100)

    @model_validator(mode='after')
    def check_distribution(self):
        kind = self.distribution or ('triangular' if self.mode is not None else 'uniform')
        required = {'uniform':set(), 'triangular':{'mode'}, 'normal':{'mean','sigma'},
                    'lognormal':{'mean','sigma'}, 'beta':{'alpha','beta'}, 'empirical':{'values'}}
        supplied = {k for k in ('mode','mean','sigma','alpha','beta','values') if getattr(self,k) is not None}
        if supplied != required[kind]:
            raise ValueError(f'{kind} requires only {sorted(required[kind])} besides bounds and target')
        if self.low >= self.high or not math.isfinite(self.high-self.low) or (kind=='lognormal' and self.low <= 0):
            raise ValueError('Invalid distribution range; lognormal requires positive bounds')
        if any(not self.low <= x <= self.high for x in (self.values or [])):
            raise ValueError('Empirical sample outside bounds')
        if self.mode is not None and not self.low <= self.mode <= self.high:
            raise ValueError('Mode must fall within bounds')
        return self


def measure(model, run, metric):
    return measure_with_unit(model, run, metric)[0]


def measure_with_unit(model, run, metric):
    maps = entity_maps(model)

    def aggregate(filters):
        observed = series(model, run, metric.variable, metric.year, None if metric.variable == 'OV' else filters)
        values = list(observed.values())
        if not values or not all(map(is_number, values)):
            raise ValueError('Missing metric values. Check run, filters and year')
        signature = None
        for identity, _ in observed:
            dims = dict(identity)
            current = (result_unit(model, maps, metric.variable, dims), dims.get('Emi'))
            if signature is not None:
                check_units(signature, current)
            signature = current
        if metric.aggregate == 'single':
            if len(values) != 1:
                raise ValueError('Narrow filters or choose an aggregation explicitly')
            return values[0], signature
        return {'sum':math.fsum, 'mean':statistics.mean, 'max':max, 'min':min}[metric.aggregate](values), signature

    value, signature = aggregate(metric.filters)
    if metric.denominator_filters is not None:
        denominator, other = aggregate(metric.denominator_filters)
        check_units(signature, other)
        if denominator == 0:
            raise ValueError('Metric denominator is zero')
        return value / denominator, 'fraction'
    return value, signature[0]


def target_columns(model, target):
    columns = [target.column]
    if target.through_year is not None:
        end = str(target.through_year)
        years = model.config['osy-years']
        columns = years[years.index(target.column):years.index(end)+1]
    return columns


def share_members(model, run, target):
    constraint = next((c for c in model.config['osy-constraints'] if c['ConId'] == target.constraint_id), None)
    if not constraint or str(constraint['Tag']) != '0':
        raise ValueError('Choose a dedicated inequality constraint by ConId')
    members = set(constraint['CM'])
    renewable = set(target.renewable_technologies)
    if len(renewable) != len(target.renewable_technologies) or not renewable < members:
        raise ValueError('Supply distinct renewable TechIds and include nonrenewables in the constraint')
    units = {t['TechId']: t['ActUnitId'] for t in model.config['osy-tech'] if t['TechId'] in members}
    if units.keys() != members or len(set(units.values())) != 1:
        raise ValueError('Constraint members must have the same activity unit')
    years = target_columns(model, target)
    if not years or target.column not in model.config['osy-years']:
        raise ValueError('Choose an ordered range of model years')
    data = effective(model, run)
    for parameter in ('UCC', 'CCM', 'CNCM'):
        for identity, row in data[parameter].items():
            if dict(identity)['ConId'] == target.constraint_id and any(row[y] != 0 for y in years):
                raise ValueError('Share constraints need zero constants and capacity coefficients')
    return sorted(members)


def change(api, model, target, order, value, members, *, validate_only=False):
    share = isinstance(target, RenewableShare)
    parameter = 'CAM' if share else target.parameter
    file, scenarios, rows = api.grid(model, parameter, target.scenario)
    if target.scenario not in order:
        raise ValueError('Inactive scenario')
    if share:
        if not 0 <= value <= 1:
            raise ValueError('Renewable share must be between zero and one')
        # share * total activity - renewable activity <= 0
        updates = {i: value - int(row['TechId'] in target.renewable_technologies)
                   for i, row in enumerate(rows) if row['ConId'] == target.constraint_id}
        if sorted(rows[i]['TechId'] for i in updates) != members:
            raise ValueError('Inconsistent membership in activity coefficients')
    else:
        if target.row >= len(rows):
            raise ValueError('Invalid target row')
        updates = {target.row: value}
    columns = target_columns(model, target)
    for index, coefficient in updates.items():
        if not columns or set(columns) - set(api.editable(rows[index])):
            raise ValueError('Invalid target columns')
        for scenario in order[order.index(target.scenario)+1:]:
            if any(scenarios[scenario][index][c] is not None for c in columns):
                raise ValueError(f'Later scenario {scenario} overrides the target')
        if not validate_only:
            rows[index].update(dict.fromkeys(columns, coefficient))
    if validate_only:
        return
    tables = read(model.path / file)
    tables[parameter] = scenarios
    write(model.path / file, tables)


class Study:
    def __init__(self, api, run, revision, targets, metric, *, job=None, saved=None):
        self.api = api
        self.run = run
        self.revision = revision
        self.targets = targets
        self.metric = metric or Metric()
        model = api.workspace.model(revision)
        self.order = active(model, run)
        self.groups = {t.constraint_id: share_members(model, run, t)
                       for t in targets if isinstance(t, RenewableShare)}
        self.rows = []
        self.job = job
        self.saved = saved or {}

    def apply(self, model, values, *, validate_only=False):
        for target, value in zip(self.targets, values, strict=True):
            members = self.groups[target.constraint_id] if isinstance(target, RenewableShare) else None
            change(self.api, model, target, self.order, value, members, validate_only=validate_only)

    def trial(self, values):
        # Replay the deterministic draw/search sequence on resume. In a bisection
        # the next input depends on previous metrics, not only the trial number.
        number = len(self.rows) + 1
        previous = self.saved.get(str(number))
        if previous is not None:
            if previous['values'] != values:
                raise ValueError('Saved trial inputs differ from the current experiment plan')
            self.rows.append(previous)
            return previous.get('metric')
        if self.job:
            self.job.begin(f'Solving {self.run}, trial {number}.')
        row = {'values': values, 'trial': number}
        with self.api.workspace.stage(self.revision, discard=True, inputs_only=True) as model:
            self.apply(model, values)
            try:
                solution = self.api.solve_model(model, self.run, revision=self.revision)
                row['objective'] = solution['objective']
                if solution.get('manifest'):
                    row['fingerprints'] = solution['manifest'].get('fingerprints', {})
                row['metric'], row['unit'] = measure_with_unit(model, self.run, self.metric)
                if not math.isfinite(row['metric']):
                    raise ValueError('Non-finite metric')
            except Exception as error:
                row.pop('metric', None)
                row['error'] = str(error)[:300] or type(error).__name__
        self.rows.append(row)
        if self.job:
            message = f"failed: {row['error'][:120]}" if 'error' in row else f"metric {row['metric']}"
            self.job.checkpoint(row, f'Trial {number}: {message}.', trial=True)
        return row.get('metric')

    def finish(self, name, **details):
        scores = [r['metric'] for r in self.rows if 'metric' in r]
        summary = {'count': len(scores), 'failed': len(self.rows)-len(scores)}
        if scores:
            summary.update(min=min(scores), max=max(scores), mean=statistics.mean(scores),
                           median=statistics.median(scores), std=statistics.pstdev(scores))
        source = self.api.workspace.model(self.revision)
        manifest = bridge_platform.build_manifest(source, self.run, 'cbc',
                                                  'partial' if summary['failed'] else 'completed', None, self.revision)
        # build_manifest already computed these on the unmodified source. Avoid
        # recomputing effective grids or substituting the last trial's inputs.
        inputs = {k: manifest['fingerprints'][k] for k in ('model_sha256', 'effective_inputs_sha256', 'formulation_sha256')}
        if self.job:
            details['job_id'] = self.job.folder.name
        info = record(self.api.workspace, 'experiments', dict(name=name, run=self.run, solver='cbc', manifest=manifest,
                      input_fingerprints=inputs,
                      scenarios=self.order, targets=[t.model_dump() for t in self.targets], metric=self.metric.model_dump(),
                      constraint_members=self.groups, summary=summary, rows=self.rows, **details))
        return output(self.api, info, 0, 25)


def output(api, info, offset, limit):
    result = info.copy()
    rows = result.pop('rows')
    result.update(bounded_page(api, rows, offset, limit, metadata=result))
    return result


def preview_plan(api, study, planned_solves, values, estimated_trials=None):
    # Validate the addresses once; value bounds have already been checked by the caller.
    with api.workspace.stage(study.revision, discard=True, inputs_only=True) as model:
        size = sum(p.stat().st_size for p in model.path.rglob('*') if p.is_file())
        study.apply(model, values, validate_only=True)
    estimated_trials = estimated_trials or planned_solves
    seconds = None
    try:
        saved = bridge_platform.load_saved_manifest(api.workspace.model(study.revision), study.run)
        if saved and saved.get('solver') == 'cbc' and saved.get('status') == 'optimal':
            elapsed = datetime.fromisoformat(saved['finished_at']) - datetime.fromisoformat(saved['started_at'])
            if elapsed.total_seconds() > 0:
                seconds = elapsed.total_seconds() * estimated_trials
    except (OSError, KeyError, ValueError, TypeError):
        pass  # A missing or legacy timing must not prevent a preview.
    return {'preview': True, 'planned_solves': planned_solves, 'estimated_trials': estimated_trials,
            'estimated_seconds': seconds, 'estimated_input_bytes': size,
            'estimate_basis': 'Last recorded CBC solve' if seconds else 'No recorded CBC timing',
            'run': study.run, 'solver': 'cbc', 'scenarios': study.order,
            'targets': [target.model_dump() for target in study.targets],
            'metric': study.metric.model_dump(), 'items': [], 'total': 0, 'next_offset': None}


def start(study, background, kind, count, validation_values, **options):
    if not background:
        return execute(study, kind, **options)
    import jobs
    ws = study.api.workspace
    study.apply(ws.model(study.revision), validation_values, validate_only=True)
    plan = dict(type=kind, planned_solves=count, options=options,
                targets=[target.model_dump() for target in study.targets], metric=study.metric.model_dump())
    return jobs.submit(study.api, ws, [study.run], study.revision, 'cbc', plan=plan)


def run_background(api, job, state):
    plan = state['plan']
    targets = [(RenewableShare if 'constraint_id' in item else Target).model_validate(item)
               for item in plan['targets']]
    study = Study(api, state['runs'][0], state['source_revision'], targets, Metric.model_validate(plan['metric']),
                  job=job, saved=state['trials'])
    return execute(study, plan['type'], **plan['options'])


def quantile(item, probability):
    width = item.high - item.low
    if item.distribution == 'empirical':
        return sorted(item.values)[min(len(item.values)-1, int(probability*len(item.values)))]
    if item.distribution == 'beta':
        from uncertainty import beta_quantile
        return item.low + width * beta_quantile(item.alpha,item.beta,probability)
    if item.distribution in ('normal','lognormal'):
        dist = statistics.NormalDist(item.mean,item.sigma)
        log = item.distribution=='lognormal'
        lo,hi = (dist.cdf(math.log(x) if log else x) for x in (item.low,item.high))
        if hi<=lo:
            raise ValueError('Normal bounds are too far into the tails for numerical resolution')
        p = lo+(hi-lo)*probability
        if p <= lo or p >= hi:
            return item.low if p <= lo else item.high
        x = dist.inv_cdf(p)
        return min(item.high,max(item.low,math.exp(x) if log else x))
    if item.mode is None:
        return item.low + width * probability
    peak = (item.mode - item.low) / width
    if probability <= peak:
        return item.low + width * math.sqrt(probability * peak)
    return item.high - width * math.sqrt((1 - probability) * (1 - peak))


def draws(inputs, samples, seed, sampling, correlation=None):
    rng = random.Random(seed)
    if correlation is not None:
        import numpy as np
        matrix = np.asarray(correlation, dtype=float)
        if (matrix.shape != (len(inputs),len(inputs)) or not np.allclose(matrix,matrix.T,rtol=0,atol=1e-12)
                or not np.allclose(matrix.diagonal(),1,rtol=0,atol=1e-12)):
            raise ValueError('Expected symmetric correlation matrix with unit diagonal')
        try:
            factor = np.linalg.cholesky(matrix)
        except np.linalg.LinAlgError as exc:
            raise ValueError('Correlation matrix must be positive definite') from exc
        latent = np.asarray([[rng.gauss(0,1) for _ in inputs] for _ in range(samples)]) @ factor.T
        if sampling == 'latin_hypercube':
            latent = latent.argsort(axis=0).argsort(axis=0)
        normal = statistics.NormalDist()
        for row in latent:
            yield [quantile(item,(int(x)+rng.random())/samples if sampling=='latin_hypercube' else normal.cdf(x))
                   for item,x in zip(inputs,row)]
        return
    if sampling == 'random':
        # Preserve the original seeded sequence, including triangular draws.
        for _ in range(samples):
            yield [quantile(i,rng.random()) if i.distribution else
                   rng.uniform(i.low, i.high) if i.mode is None else rng.triangular(i.low, i.high, i.mode)
                   for i in inputs]
    elif sampling == 'latin_hypercube':
        # Each input visits every equal-probability stratum exactly once.
        strata = [rng.sample(range(samples), samples) for _ in inputs]
        for positions in zip(*strata):
            yield [quantile(item, (index + rng.random()) / samples) for item, index in zip(inputs, positions)]
    else:
        raise ValueError('Unknown sampling method')


def execute(study, kind, **options):
    if kind == 'sensitivity_analysis':
        for value in options['values']:
            study.trial([value])
        direction = -1 if options['maximize'] else 1
        study.rows.sort(key=lambda row: ('error' in row, direction * row.get('metric', 0)))
        return study.finish('Sensitivity analysis', **options)
    if kind == 'monte_carlo':
        inputs = [Distribution.model_validate(item) for item in options['distributions']]
        for values in draws(inputs, options['samples'], options['seed'], options.get('sampling', 'random'), options.get('correlation')):
            study.trial(values)
        return study.finish('Monte Carlo', **options)
    if kind == 'global_sensitivity':
        from uncertainty import run_design
        return run_design(study, options)
    if kind == 'find_break_even':
        return bisect(study, **options)
    raise ValueError('Unknown experiment type')


def bisect(study, low, high, goal, tolerance):
    a, b = study.trial([low]), study.trial([high])
    status = 'unbracketed'
    if a is None or b is None:
        status = 'failed'
    elif min(a, b) <= goal <= max(a, b):
        status = 'bracketed'
        for _ in range(32):
            if goal == a or goal == b:
                low = high = low if goal == a else high
                break
            if high - low <= tolerance:
                break
            mid = (low + high) / 2
            score = study.trial([mid])
            if score is None:
                status = 'failed'
                break
            if not min(a, b) <= score <= max(a, b):
                status = 'nonmonotone'
                break
            if min(a, score) <= goal <= max(a, score):
                high, b = mid, score
            else:
                low, a = mid, score
        if status == 'bracketed' and high - low > tolerance:
            status = 'iteration_limit'
    return study.finish('Policy search', status=status, goal=goal, tolerance=tolerance, bracket=[low, high],
                        estimate=(low+high)/2 if status == 'bracketed' else None)


def register(api):
    ws = api.workspace

    @api.tool
    def batch_solve(runs: Annotated[list[str], Field(min_length=1, max_length=25)], expected_revision: str) -> api.Result:
        """Solve distinct runs with CBC in one working revision. A failed solve rolls back the entire batch."""
        if len(set(runs)) != len(runs):
            raise ValueError('Duplicate run')
        with ws.stage(expected_revision, omit_runs=runs) as model:
            rows = [api.solve_model(model, run, revision=expected_revision) for run in runs]
        return {'items': sorted(rows, key=lambda row: row['objective'])}

    @api.tool
    def sensitivity_analysis(run: str, target: Target | RenewableShare, values: Annotated[list[FiniteFloat], Field(min_length=1, max_length=100)],
                             expected_revision: str, metric: Metric | None = None, maximize: bool = False,
                             preview: bool = False, background: bool = False) -> api.Result:
        """Sweep a parameter or minimum renewable share on copies. through_year is inclusive. background=true returns a resumable job."""
        if isinstance(target, RenewableShare) and any(not 0 <= v <= 1 for v in values):
            raise ValueError('Renewable share must be between zero and one')
        study = Study(api, run, expected_revision, [target], metric)
        if preview:
            result = preview_plan(api, study, len(values), [values[0]])
            result.update({'values': values, 'maximize': maximize, 'revision': expected_revision})
            return result
        return start(study, background, 'sensitivity_analysis', len(values), [values[0]], values=values, maximize=maximize)

    @api.tool
    def experiment(experiment_id: str, offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Read a saved experiment, assumptions, sample statistics and individual trials by ID."""
        info = read(folder(ws, 'experiments', experiment_id) / 'record.json')
        return output(api, info, offset, limit)

    @api.tool
    def monte_carlo(run: str, inputs: Annotated[list[Distribution], Field(min_length=1, max_length=12)],
                    samples: Annotated[int, Field(ge=2, le=500)], seed: int, expected_revision: str,
                    metric: Metric | None = None, preview: bool = False, background: bool = False,
                    sampling: Literal['random', 'latin_hypercube'] = 'random',
                    correlation: list[list[FiniteFloat]] | None = None) -> api.Result:
        """Seeded bounded uniform, triangular, normal, lognormal, beta or empirical draws. Optional Gaussian copula correlation. Latin hypercube preserves marginal strata. Supports resumable jobs."""
        model = ws.model(expected_revision)
        cells = set()
        for item in inputs:
            target = item.target
            for column in target_columns(model, target):
                address = (target.parameter, target.row, column)
                if address in cells:
                    raise ValueError('Overlapping parameter targets')
                cells.add(address)
            if item.low >= item.high or (item.mode is not None and not item.low <= item.mode <= item.high):
                raise ValueError('Invalid distribution range or mode')
        study = Study(api, run, expected_revision, [i.target for i in inputs], metric)
        next(draws(inputs, samples, seed, sampling, correlation))
        if preview:
            result = preview_plan(api, study, samples, [item.low for item in inputs])
            result.update({'seed': seed, 'sampling': sampling, 'correlation': correlation, 'distributions': [item.model_dump() for item in inputs],
                           'revision': expected_revision})
            return result
        return start(study, background, 'monte_carlo', samples, [item.low for item in inputs],
                     seed=seed, samples=samples, sampling=sampling, correlation=correlation, distributions=[item.model_dump() for item in inputs])

    @api.tool
    def find_break_even(run: str, target: Target | RenewableShare, low: FiniteFloat, high: FiniteFloat, goal: FiniteFloat,
                        tolerance: Annotated[FiniteFloat, Field(gt=0)], expected_revision: str,
                        metric: Metric | None = None, preview: bool = False, background: bool = False) -> api.Result:
        """Bisect a monotone response with tolerance in input units. Inspect the bracket for jumps. background=true returns a resumable job."""
        if high <= low:
            raise ValueError('Expected low < high')
        if isinstance(target, RenewableShare) and not 0 <= low < high <= 1:
            raise ValueError('Renewable share bounds must be between zero and one')
        study = Study(api, run, expected_revision, [target], metric)
        if preview:
            width, trials = high - low, 2
            while width > tolerance and trials < 34:
                width /= 2
                trials += 1
            result = preview_plan(api, study, 34, [low], trials)
            result.update({'goal': goal, 'tolerance': tolerance, 'bracket': [low, high], 'status': 'preview', 'revision': expected_revision})
            return result
        return start(study, background, 'find_break_even', 34, [low], low=low, high=high, goal=goal, tolerance=tolerance)
