"""Global sensitivity designs, saved experiment statistics and decision analysis."""
import math
import random
import statistics
from typing import Annotated, Literal
from itertools import groupby

from pydantic import Field, FiniteFloat

from analytics import is_number
from experiments import Distribution, Metric, Study, preview_plan, quantile, start, target_columns
from history import folder
from workspace import read


def beta_quantile(a, b, p):
    """Invert regularized incomplete beta by bisection; use the smaller tail."""
    def tail(x, a, b):
        # Continued fraction for incomplete beta, evaluated by modified Lentz.
        def safe(v):
            return v if abs(v)>1e-280 else 1e-280
        c = 1.
        d = h = 1/safe(1-(a+b)*x/(a+1))
        for m in range(1,301):
            u = a+2*m
            for term in (m*(b-m)*x/((u-1)*u), -(a+m)*(a+b+m)*x/(u*(u+1))):
                d = 1/safe(1+term*d)
                c = safe(1+term/c)
                h *= d*c
            if abs(d*c-1)<1e-13:
                return h/a * math.exp(math.lgamma(a+b)-math.lgamma(a)-math.lgamma(b)
                                      +a*math.log(x)+b*math.log1p(-x))
        raise ValueError('Beta CDF did not converge')
    if p in (0,1):
        return p
    lo,hi = 0.,1.
    for _ in range(55):
        x = (lo+hi)/2
        if x in (lo,hi):
            break
        cdf = tail(x,a,b) if x < (a+1)/(a+b+2) else 1-tail(1-x,b,a)
        if cdf < p:
            lo = x
        else:
            hi = x
    return (lo+hi)/2


def design(method, d, n, seed):
    rng = random.Random(seed)
    points = []
    for _ in range(n):
        if method == 'morris':
            # Four levels, delta = 2/3. Each trajectory changes one coordinate at a time.
            x = [rng.randrange(4)/3 for _ in range(d)]
            points.append(x)
            for j in rng.sample(range(d), d):
                x = x.copy()
                x[j] = ((round(x[j]*3)+2)%4)/3
                points.append(x)
        else:
            a,b = [[rng.random() for _ in range(d)] for _ in range(2)]
            points.extend([a,b])
            points.extend(a[:j]+[b[j]]+a[j+1:] for j in range(d))
    return points


def indices(method, points, values, d):
    if any(v is None for v in values):
        return []  # Do not silently condition the design on solver success.
    if method=='morris':
        effects = [[] for _ in range(d)]
        for i in range(len(values)-1):
            if (i+1)%(d+1):
                j = next(k for k in range(d) if points[i][k]!=points[i+1][k])
                effects[j].append((values[i+1]-values[i])/(points[i+1][j]-points[i][j]))
        return [dict(mu=statistics.mean(e),mu_star=statistics.mean(map(abs,e)),sigma=statistics.stdev(e)) for e in effects]
    a,b = values[::d+2], values[1::d+2]
    variance = statistics.variance(a+b)
    if not variance:
        return []
    result = []
    for j in range(d):
        mixed = values[j+2::d+2]
        def jansen(sample):
            return statistics.mean((x-y)**2 for x,y in zip(sample,mixed))/(2*variance)
        result.append(dict(first=1-jansen(b), total=jansen(a)))
    return result


def run_design(study, options):
    inputs = [Distribution.model_validate(item) for item in options['distributions']]
    points = design(options['method'],len(inputs),options['samples'],options['seed'])
    scores = [study.trial([quantile(item,x) for item,x in zip(inputs,row)]) for row in points]
    result = indices(options['method'], points, scores, len(inputs))
    return study.finish('Global sensitivity', **options, indices=result,
                        note='Input order, independent marginal quantiles. Failed design or zero Sobol variance: empty indices. Small samples can yield indices outside [0,1].')


def partial_ranks(rows, scores, d):
    import numpy as np
    if not d or len(rows)<=d+1:
        return [None]*d
    x = np.array([ranks([row['values'][j] for row in rows]) for j in range(d)]).T
    y = np.array(ranks(scores))
    result = []
    for j in range(d):
        z = np.column_stack((np.ones(len(y)),np.delete(x,j,axis=1)))
        pair = np.column_stack((x[:,j],y))
        residual = pair-z@np.linalg.lstsq(z,pair,rcond=None)[0]
        result.append(float(np.corrcoef(residual.T)[0,1]) if min(residual.std(axis=0))>1e-9 else None)
    return result


def ranks(values):
    ordered = sorted(range(len(values)), key=values.__getitem__)
    result = [0] * len(values)
    start = 1
    for _, group in groupby(ordered, key=values.__getitem__):
        ties = list(group)
        for index in ties:
            result[index] = start + (len(ties) - 1) / 2
        start += len(ties)
    return result


def register(api):
    @api.tool
    def global_sensitivity(run: str, inputs: Annotated[list[Distribution], Field(min_length=1,max_length=12)],
                           samples: Annotated[int,Field(ge=2,le=250)], seed: int, expected_revision: str,
                           method: Literal['morris','sobol']='morris', metric: Metric | None = None,
                           preview: bool=False, background: bool=False) -> api.Result:
        """Morris trajectories or Jansen Sobol first/total effects. Independent inputs. samples counts trajectories or paired designs. Preview first; up to 500 CBC solves."""
        model = api.workspace.model(expected_revision)
        cells = [(i.target.parameter,i.target.row,c) for i in inputs for c in target_columns(model,i.target)]
        count = samples*(len(inputs)+(1 if method=='morris' else 2))
        if len(cells)!=len(set(cells)) or count>500:
            raise ValueError('Use distinct target cells and at most 500 solves')
        study = Study(api,run,expected_revision,[i.target for i in inputs],metric)
        values = [quantile(i,.5) for i in inputs]
        if preview:
            return dict(preview_plan(api,study,count,values),method=method)
        result = start(study,background,'global_sensitivity',count,values,method=method,seed=seed,
                       samples=samples,distributions=[i.model_dump() for i in inputs])
        return dict(result, method=method)

    @api.tool
    def decision_analysis(costs: dict[str,list[FiniteFloat]], unit: str,
                          probabilities: list[FiniteFloat] | None = None) -> api.Result:
        """Compare alternatives under aligned states. Minimize expected cost or worst regret. EVPI assumes perfect information before choosing. Defaults to equally likely states."""
        n = len(next(iter(costs.values()), []))
        if not unit.strip() or not 2<=len(costs)<=100 or not 2<=n<=500 or any(len(v)!=n for v in costs.values()):
            raise ValueError('Supply 2–100 alternatives over 2–500 aligned states in a common unit')
        probs = probabilities if probabilities is not None else [1/n]*n
        if len(probs)!=n or min(probs)<0 or not math.isclose(math.fsum(probs),1,abs_tol=1e-10):
            raise ValueError('Supply one probability per state summing to one')
        oracle = list(map(min,zip(*costs.values())))
        def expected(row):
            return math.fsum(x*p for x,p in zip(row,probs))
        items = [dict(name=name,expected_cost=expected(row),worst_cost=max(row),
                      max_regret=max(x-y for x,y in zip(row,oracle))) for name,row in costs.items()]
        def winners(key):
            best = min(r[key] for r in items)
            return [r['name'] for r in items if r[key]==best]
        return dict(items=items, unit=unit, minimax_regret=winners('max_regret'), minimum_expected_cost=winners('expected_cost'),
                    evpi=min(r['expected_cost'] for r in items)-expected(oracle))

    @api.tool
    def experiment_statistics(experiment_id: str, threshold: FiniteFloat | None = None,
                              bootstrap: Annotated[int,Field(ge=0,le=5000)] = 0, seed: int = 0) -> api.Result:
        """Summarize successful trials with percentiles, threshold frequency, Spearman and partial rank correlations. For random Monte Carlo choose 100–5000 bootstrap resamples for a 95% mean interval. No new solves."""
        study = read(folder(api.workspace, 'experiments', experiment_id) / 'record.json')
        rows = [r for r in study['rows'] if 'error' not in r and is_number(r.get('metric'))]
        if len(rows) < 2:
            raise ValueError('At least two successful trials are required')
        scores = [r['metric'] for r in rows]
        quantiles = statistics.quantiles(scores, n=100, method='inclusive')
        ranked = ranks(scores)
        sensitivity = []
        partial = partial_ranks(rows,scores,len(study['targets']))
        interval = None
        if bootstrap:
            if bootstrap<100 or study.get('name')!='Monte Carlo' or study.get('sampling','random')!='random':
                raise ValueError('Use 100–5000 resamples of an independent random Monte Carlo study')
            rng = random.Random(seed)
            means = sorted(statistics.fmean(rng.choices(scores,k=len(scores))) for _ in range(bootstrap))
            interval = [means[int((bootstrap-1)*p)] for p in (.025,.975)]
        for i, target in enumerate(study['targets']):
            inputs = [row['values'][i] for row in rows]
            rho = None
            if len(set(inputs)) > 1 and len(set(scores)) > 1:
                rho = statistics.correlation(ranks(inputs), ranked)
            sensitivity.append(dict(target=target, spearman=rho, partial_rank=partial[i]))
        return dict(experiment_id=experiment_id, metric=study.get('metric'), seed=study.get('seed'),
                    successful=len(scores), failed=len(study['rows']) - len(scores), mean_ci95=interval,
                    bootstrap=bootstrap, bootstrap_seed=seed,
                    percentiles={str(q): quantiles[q-1] for q in (5, 10, 25, 50, 75, 90, 95)},
                    threshold=threshold, fraction_at_or_above=None if threshold is None else
                    sum(score >= threshold for score in scores) / len(scores), sensitivity=sensitivity,
                    assumptions=['Percentiles interpolate between ordered successful trials. Failures are excluded.',
                                 'Frequencies describe the sampled trials. Sweeps and searches do not estimate probabilities.',
                                 'Spearman correlations use average ranks for ties and are undefined for constant inputs or scores.'])
