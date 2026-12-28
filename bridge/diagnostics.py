"""Cross-solve the same exported LP; match CBC row activities with GLPK row bounds."""
import math
import re
import subprocess
from time import monotonic
from typing import Annotated

from pydantic import Field, FiniteFloat

from bridge_platform import solver_version


def execute(args, timeout):
    started = monotonic()
    try:
        process = subprocess.run(args, text=True, capture_output=True, stdin=subprocess.DEVNULL,
                                 timeout=timeout, errors='replace')
    except subprocess.TimeoutExpired:
        return dict(status='timeout', seconds=monotonic()-started, objective=None)
    log = process.stdout + process.stderr
    warnings = [line[:200] for line in log.splitlines() if re.search('warning|unstable|instability|ill.conditioned', line, re.I)]
    return dict(status='error' if process.returncode else 'unknown', seconds=monotonic()-started,
                warnings=warnings[:10], log_tail=log[-800:], objective=None)


def analyze(matrix, solution, tolerance):
    names, bounds = {}, {}
    smallest, largest = math.inf, 0
    with matrix.open() as file:
        for line in file:
            fields = line.split()
            if not fields:
                continue
            if fields[:2] == ['n','i']:
                names[fields[2]] = fields[3]
            elif fields[0] == 'i':
                bounds[fields[1]] = (fields[2], [float(v) for v in fields[3:]])
            elif fields[0] == 'a' and fields[1] != '0':
                magnitude = abs(float(fields[3]))
                if magnitude:
                    smallest, largest = min(smallest, magnitude), max(largest, magnitude)
    # GLPK omits the default row descriptor (fixed at zero). Export the
    # matrix from the LP to match CBC's names, including bracket conversion.
    constraints = {name: bounds.get(i, ('s', [0.])) for i,name in names.items()}
    binding, matched, violations = [], 0, 0
    if solution:
        with solution.open() as file:
            for line in file:
                fields = line.split()
                if fields[:1] == ['**']:
                    fields = fields[1:]
                if len(fields) != 4 or fields[1] not in constraints:
                    continue
                name = fields[1]
                kind, endpoints = constraints[name]
                if not endpoints:
                    continue
                matched += 1
                value = float(fields[2])
                scale = max(1,abs(value))
                slack = {'s': -abs(value-endpoints[0]), 'u': endpoints[0]-value,
                         'l': value-endpoints[0], 'd': min(value-endpoints[0], endpoints[-1]-value)}[kind]
                if slack < -tolerance*scale:
                    violations += 1
                elif abs(slack) <= tolerance*scale:
                    binding.append(dict(name=name, activity=value, dual=float(fields[3]), equality=kind=='s'))
    binding.sort(key=lambda r: (r['equality'], -abs(r['dual'])))
    spread = largest/smallest if largest else None
    return dict(constraints=len(constraints), matched=matched, binding=len(binding), binding_sample=binding[:30],
                apparent_violations=violations, coefficient_ratio=spread, scaling_review=bool(spread and spread>1e8))


def register(api):
    @api.tool
    def solver_diagnostics(run: str, expected_revision: str, time_limit: Annotated[int,Field(ge=1,le=3600)] = 120,
                           tolerance: Annotated[FiniteFloat,Field(gt=0,le=.01)] = 1e-6) -> api.Result:
        """Compare CBC and GLPK on the same disposable LP. Limit each process in seconds. Review scaling, reported row activity and binding constraints within relative tolerance."""
        with api.workspace.stage(expected_revision, discard=True, inputs_only=True) as model:
            service = api.generate_data(model, run)
            path = model.run_path(run)
            data, lp, matrix = path/'data_processed.txt', path/'lp.lp', path/'matrix.glp'
            service.preprocessData(path/'data.txt', data)
            generation = execute(['glpsol','--check','-m',service.osemosysFile,'-d',data,'--wlp',lp], time_limit)
            if generation['status'] in ('timeout','error') or not lp.exists():
                raise ValueError('LP generation failed: ' + str(generation))
            cbc, glpk = path/'cbc.txt', path/'glpk.txt'
            solvers = {}
            for key, output, args, pattern in [
                ('cbc', cbc, ['cbc',lp,'-seconds',str(time_limit),'solve','-printing','all','-solu',cbc],
                 r'^Optimal\s+- objective value\s+(\S+)'),
                ('glpk', glpk, ['glpsol','--lp',lp,'--wglp',matrix,'--tmlim',str(time_limit),'-o',glpk],
                 r'Status:\s+(?:INTEGER )?OPTIMAL\s+Objective:.*?=\s*(\S+)')]:
                result = execute(args, time_limit+2)
                result['version'] = solver_version(key)
                if output.is_file() and result['status']=='unknown':
                    with output.open() as f:
                        header = ''.join(f.readline() for _ in range(10))
                    match = re.search(pattern, header)
                    if match and math.isfinite(float(match[1])):
                        result.update(status='optimal', objective=float(match[1]))
                    else:
                        status = 'nonoptimal'
                        if re.search(r'^(?:Status:\s*)?(?:INTEGER )?(?:INFEASIBLE|EMPTY)\b', header, re.I | re.M):
                            status = 'infeasible'
                        elif re.search(r'^(?:Status:\s*)?UNBOUNDED\b', header, re.I | re.M):
                            status = 'unbounded'
                        elif 'TIME LIMIT EXCEEDED' in result['log_tail'] or header.startswith('Stopped on time'):
                            status = 'time_limit'
                        result.update(status=status, header=header[:500])
                solvers[key] = result
            a,b = [r['objective'] for r in solvers.values()]
            agree = None not in (a,b) and math.isclose(a,b,abs_tol=tolerance,rel_tol=tolerance)
            rows = dict(constraints=0, matched=0, binding=0, binding_sample=[], apparent_violations=None,
                        coefficient_ratio=None, scaling_review=None, matrix_available=False)
            if matrix.is_file() and solvers['glpk']['status'] not in ('timeout','error'):
                rows.update(analyze(matrix, cbc if a is not None else None, tolerance), matrix_available=True)
                if a is None:
                    rows['apparent_violations'] = None
            return dict(run=run, agree=agree, solvers=solvers, tolerance=tolerance, **rows,
                        notes=['Matched named CBC rows only. Equalities count as binding. Printed activities are rounded.',
                               'Dual values are not reliable marginal prices for integer solutions. No IIS is inferred.'])
