"""Bounded coordinate search on disposable CBC copies, with separate holdout scores."""
import math
import time
from secrets import token_hex
from typing import Annotated, Literal

from pydantic import BaseModel, Field, FiniteFloat

from analytics import entity_maps, is_number, normalize_filters, result_unit
from bridge_platform import now, input_fingerprints, solver_version
from experiments import Metric, Study, Target, measure_with_unit, target_columns
from transforms import affected_runs, save_changes
from workspace import read, write


class Parameter(BaseModel, extra='forbid'):
    target: Target
    low: FiniteFloat
    high: FiniteFloat


class Observation(BaseModel, extra='forbid'):
    variable: Literal['PBT_y', 'UBT_y', 'TCA', 'NC', 'ATE', 'TATABM']
    year: int
    filters: dict[str, str | int]
    unit: str
    observed: FiniteFloat
    scale: FiniteFloat = Field(default=1, gt=0)
    weight: FiniteFloat = Field(default=1, gt=0)
    validation: bool = False


Parameters = Annotated[list[Parameter], Field(min_length=1, max_length=12)]
Observations = Annotated[list[Observation], Field(min_length=1, max_length=100)]
Budget = Annotated[int, Field(ge=3, le=200)]
Penalty = Annotated[FiniteFloat, Field(ge=0)]
AUDIT = 'calibration_history.json'


def prepare(api, study, parameters, observations, budget):
    model = api.workspace.model(study.revision)
    study.apply(model, [p.low for p in parameters], validate_only=True)
    cells, initial = set(), []
    for p in parameters:
        t = p.target
        _, table, _ = api.grid(model, t.parameter, t.scenario)
        values = set()
        for col in target_columns(model, t):
            key = (t.parameter, t.row, col)
            if key in cells:
                raise ValueError('Overlapping calibration targets')
            cells.add(key)
            values.add(next((table[s][t.row][col] for s in reversed(study.order)
                             if table[s][t.row][col] is not None), None))
        if len(values) != 1 or not is_number(value := values.pop()) or not p.low <= value <= p.high or p.low >= p.high:
            raise ValueError('Choose increasing bounds containing one constant effective starting value per target')
        if t.parameter in ('CF', 'AF') and not 0 <= p.low < p.high <= 1:
            raise ValueError('Fraction bounds must be within [0,1]')
        initial.append(value)
    if len(cells) > 200 or budget < 1 + 2*len(parameters):
        raise ValueError('Limit calibration to 200 cells and budget at least 1 + 2 per parameter')
    maps = entity_maps(model)
    seen = set()
    for obs in observations:
        dims = {k: next(iter(v)) for k, v in normalize_filters(model, obs.filters).items()}
        key = (obs.variable, obs.year, tuple(sorted(dims.items())))
        if key in seen or str(obs.year) not in model.config['osy-years']:
            raise ValueError('Choose distinct observations within the model horizon')
        seen.add(key)
        if result_unit(model, maps, obs.variable, dims) != obs.unit:
            raise ValueError('Observation unit differs from the model unit')
    training = sum(not o.validation for o in observations)
    if not training:
        raise ValueError('Supply training observations')
    return dict(run=study.run, initial=initial, planned_solves=budget, training=training,
                validation=len(observations)-training, solver='cbc', method='bounded coordinate search',
                objective='weighted mean squared error divided by observation scales squared + normalized L2 penalty')


def score(model, run, observations, validation):
    residuals, weights = [], []
    for obs in observations:
        if obs.validation != validation:
            continue
        value, unit = measure_with_unit(model, run, Metric(variable=obs.variable, year=obs.year,
                                                          filters=obs.filters, aggregate='sum'))
        if unit != obs.unit:
            raise ValueError('Inconsistent observation units')
        residuals.append(obs.weight * ((value-obs.observed)/obs.scale)**2)
        weights.append(obs.weight)
    return math.fsum(residuals)/math.fsum(weights) if weights else None


def fit(api, study, plan, parameters, observations, penalty):
    trials = []
    seen = set()
    initial = plan['initial']
    widths = [p.high-p.low for p in parameters]

    def evaluate(values):
        if tuple(values) in seen or len(trials) >= plan['planned_solves']:
            return
        seen.add(tuple(values))
        trial = dict(values=values)
        trials.append(trial)
        with api.workspace.stage(study.revision, discard=True, inputs_only=True) as model:
            study.apply(model, values)
            try:
                api.solve_model(model, study.run, revision=study.revision)
                training = score(model, study.run, observations, False)
                adjustment = math.fsum(((x-x0)/w)**2 for x, x0, w in zip(values, initial, widths))
                trial.update(training_loss=training, loss=training + penalty*adjustment)
            except (ValueError, ArithmeticError) as exc:
                trial['error'] = str(exc)[:250]
                return
            # A missing validation prediction must never change candidate selection.
            try:
                trial['validation_loss'] = score(model, study.run, observations, True)
            except (ValueError, ArithmeticError) as exc:
                trial.update(validation_loss=None, validation_error=str(exc)[:250])

    evaluate(initial)
    if 'error' in trials[0]:
        raise ValueError('Baseline calibration failed: ' + trials[0]['error'])
    best = trials[0]
    step = .25
    while len(trials) < plan['planned_solves'] and step >= 1e-6:
        previous = best
        for i, p in enumerate(parameters):
            center = best['values']
            for sign in (1, -1):
                values = center.copy()
                values[i] = min(p.high, max(p.low, center[i] + sign*step*widths[i]))
                evaluate(values)
            best = min(trials, key=lambda r: r.get('loss', math.inf))
        if previous is best:
            step /= 2
    near = [r['values'] for r in trials if r.get('loss', math.inf) <= best['loss']*1.05 + 1e-10]
    warnings = ['Local fit only. Near-best sampled ranges are not statistical confidence intervals.']
    if len(near) > 1 or plan['training'] < len(parameters):
        warnings.append('Weak identification possible: multiple near-best fits or too few observations.')
    if best['validation_loss'] is None:
        warnings.append('No complete held-out score available.')
    elif trials[0]['validation_loss'] is not None and best['validation_loss'] > trials[0]['validation_loss']:
        warnings.append('Held-out loss increased. Review for overfitting before applying.')
    return dict(baseline=trials[0], best=best, trials=trials, solves=len(trials), warnings=warnings,
                failed=sum('error' in r for r in trials), near_best_ranges=[[min(v), max(v)] for v in zip(*near)])


def edits(api, model, parameters, values):
    files, changes = {}, []
    for param, value in zip(parameters, values, strict=True):
        t = param.target
        name, _, _ = api.grid(model, t.parameter, t.scenario)
        if name not in files:
            files[name] = read(model.path / name)
        row = files[name][t.parameter][t.scenario][t.row]
        for col in target_columns(model, t):
            if row[col] != value:
                changes.append(dict(parameter=t.parameter, scenario=t.scenario, row=t.row, column=col,
                                    before=row[col], after=value))
                row[col] = value
    tables = {k: v for f in files.values() for k, v in f.items()}
    return changes, affected_runs(model, tables, changes), files


def register(api):
    ws = api.workspace

    @api.tool
    def preview_calibration(run: str, parameters: Parameters, observations: Observations, expected_revision: str,
                            budget: Budget = 25, penalty: Penalty = 0) -> api.Result:
        """Check bounded constant targets, annual observations, units and CBC solve budget without fitting."""
        study = Study(api, run, expected_revision, [p.target for p in parameters], None)
        return dict(prepare(api, study, parameters, observations, budget), penalty=penalty)

    @api.tool
    def run_calibration(run: str, parameters: Parameters, observations: Observations, expected_revision: str,
                        budget: Budget = 25, penalty: Penalty = 0) -> api.Result:
        """Fit bounded parameters on disposable CBC copies. Sum matching annual observations. Validation rows never select a fit. Review changes before applying."""
        if len(ws.pending) >= 100:
            raise ValueError('Too many pending previews')
        study = Study(api, run, expected_revision, [p.target for p in parameters], None)
        plan = prepare(api, study, parameters, observations, budget)
        result = fit(api, study, plan, parameters, observations, penalty)
        model = ws.model(expected_revision)
        changes, runs, _ = edits(api, model, parameters, result['best']['values'])
        key = token_hex(12)
        record = dict(plan, **result, calibration_id=key, penalty=penalty, previous_revision=expected_revision,
                      parameters=[p.model_dump() for p in parameters], observations=[o.model_dump() for o in observations],
                      changes=changes, affected_runs=runs, solver_version=solver_version('cbc'),
                      fingerprints=input_fingerprints(model, run))
        ws.pending[key] = ('calibration', record, time.monotonic())
        return {k:v for k,v in record.items() if k not in ('trials', 'parameters', 'observations')}

    @api.tool
    def calibration_results(calibration_id: str, offset: api.Offset = 0, limit: api.Limit = 10) -> api.Result:
        """Review a pending or applied fit, proposed changes and paged trial losses."""
        model = ws.model()
        pending = ws.pending.get(calibration_id)
        if pending and pending[0] == 'calibration':
            record = pending[1]
        else:
            path = model.path / AUDIT
            record = next((r for r in (read(path) if path.exists() else []) if r['calibration_id'] == calibration_id), None)
        if not record:
            raise ValueError('Unknown calibration ID')
        return {k:v for k,v in record.items() if k != 'trials'} | api.page(record['trials'], offset, limit)

    @api.tool
    def apply_calibration(calibration_id: str, expected_revision: str, justification: api.Description) -> api.Result:
        """Apply a reviewed improvement to the same revision, record its inputs and losses, and clear affected runs."""
        source = ws.model(expected_revision)
        pending = ws.pending.get(calibration_id)
        if not pending or pending[0] != 'calibration' or not justification.strip():
            raise ValueError('Supply a pending calibration ID and justification')
        record = pending[1]
        if record['previous_revision'] != expected_revision or record['best']['loss'] >= record['baseline']['loss']:
            raise ValueError('Require an improved fit on this revision')
        params = [Parameter.model_validate(p) for p in record['parameters']]
        changes, runs, files = edits(api, source, params, record['best']['values'])
        if changes != record['changes'] or runs != record['affected_runs']:
            raise ValueError('Calibration inputs changed')
        with ws.stage(expected_revision, omit_runs=runs) as model:
            save_changes(model, runs, files)
            path = model.path / AUDIT
            history = read(path) if path.exists() else []
            history.append(dict(record, justification=justification.strip(), applied_at=now()))
            write(path, history)
        return dict(run=record['run'], changed=True, updated=len(changes), affected_runs=runs)
