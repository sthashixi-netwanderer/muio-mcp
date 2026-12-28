"""Reproducibility manifests and structured bridge errors."""
import hashlib
import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from contextlib import contextmanager

from mcp.server.fastmcp.prompts.base import UserMessage

from analysis_tools import active, effective
from history import entries as history_entries
from workspace import LOCAL, ROOT, Workspace


class BridgeError(ValueError):
    def __init__(self, message, code='ERROR', suggestions=None, recommended_tool=None, details=None):
        super().__init__(message)
        self.code = code
        self.suggestions = list(suggestions or [])
        self.recommended_tool = recommended_tool
        self.details = details or {}


def now():
    return datetime.now(timezone.utc).isoformat()


def canonical(value):
    if isinstance(value, dict):
        return {str(key): canonical(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [canonical(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def canonical_hash(value):
    payload = json.dumps(canonical(value), sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def file_hash(path):
    path = Path(path)
    if not path.is_file() or path.is_symlink():
        return None
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def combined_hash(paths):
    digest = hashlib.sha256()
    found = False
    for path in paths:
        path = Path(path)
        if path.is_file() and not path.is_symlink():
            found = True
            digest.update(path.name.encode())
            with path.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(chunk)
    return digest.hexdigest() if found else None


_solver_versions = {}


def solver_version(solver):
    if solver in _solver_versions:
        return _solver_versions[solver]
    executable = shutil.which('cbc' if solver == 'cbc' else 'glpsol')
    version = None
    if executable:
        args = [executable, '-stop' if solver == 'cbc' else '--version']
        try:
            result = subprocess.run(args, capture_output=True, text=True, timeout=3, stdin=subprocess.DEVNULL)
            match = re.search(r'(?:Version:|GLPK LP/MIP Solver)\s+(\d+(?:\.\d+)+)', result.stdout or result.stderr or '')
            version = match[1] if match and result.returncode == 0 else None
        except Exception:
            version = None
    _solver_versions[solver] = version
    return version


def input_fingerprints(model, run):
    # Publishing under another name, changing prose or adding an inactive
    # scenario leaves the formulation and effective model unchanged.
    structure = {k: v for k, v in model.config.items()
                 if k not in ('osy-casename', 'osy-desc', 'osy-date', 'osy-scenarios')}
    return {'model_sha256': canonical_hash(structure),
            'effective_inputs_sha256': canonical_hash(effective(model, run)),
            'formulation_sha256': file_hash(LOCAL.parent / 'SOLVERs/model.v.5.7.txt')}


def build_manifest(model, run, solver='cbc', status='unknown', objective=None, revision=None,
                   started_at=None, finished_at=None):
    run_path = model.run_path(run)
    csv_dir = run_path / 'csv'
    # WindowsPath ordering folds case. Preserve the same digest in ZIP transfers.
    result_tables = sorted(csv_dir.glob('*.csv'), key=lambda p: p.name) if csv_dir.is_dir() else []
    return {
        'run': run,
        'solver': solver,
        'solver_version': solver_version(solver),
        'solver_options': {'lp_export': 'glpsol --check --wlp', 'solve': 'solve -printing all' if solver == 'cbc' else '--lp'},
        'status': status,
        'objective': objective,
        'model': model.config.get('osy-casename'),
        'study_id': model.study_id,
        'model_revision': revision,
        'scenario_order': active(model, run),
        'started_at': started_at,
        'finished_at': finished_at or now(),
        'fingerprints': {
            **input_fingerprints(model, run),
            'data_sha256': file_hash(run_path / 'data.txt'),
            'processed_sha256': file_hash(run_path / 'data_processed.txt'),
            'results_sha256': file_hash(run_path / 'results.txt'),
            'result_tables_sha256': combined_hash(result_tables),
            'pivots_sha256': model.pivot_hash(run),
        },
    }


def save_manifest(model, manifest):
    folder = model.path / 'manifests'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{manifest['run']}.json"
    path.write_text(json.dumps(manifest, indent=2, allow_nan=False), encoding='utf-8')
    return path


def load_saved_manifest(model, run):
    model.run_path(run)
    path = model.path / 'manifests' / f'{run}.json'
    if path.is_file() and not path.is_symlink():
        return json.loads(path.read_text(encoding='utf-8'))
    return None


def current_manifest(model, run, revision, solver='cbc'):
    saved = load_saved_manifest(model, run)
    current = build_manifest(model, run, saved['solver'] if saved else solver, revision=revision)
    has_output = bool(current['fingerprints']['results_sha256'] or current['fingerprints']['pivots_sha256'])
    current.update(status='unverified' if has_output else 'unsolved', requires_solve=True,
                   saved_matches_current=False, finished_at=None)
    if saved:
        # Pre-package manifests did not record the processed input. Keep older
        # results readable; packaging requires a fresh, fully recorded solve.
        if 'processed_sha256' not in saved.get('fingerprints', {}):
            current['fingerprints'].pop('processed_sha256')
        matches = (saved.get('fingerprints') == current['fingerprints'] and
                   saved.get('scenario_order') == current['scenario_order'] and
                   saved.get('study_id') == model.study_id and has_output)
        current.update(saved_manifest=saved, saved_matches_current=matches)
        if matches:
            current.update({key: saved.get(key) for key in ('solver_version', 'solver_options', 'started_at',
                                                            'finished_at', 'objective', 'status')})
            current.update(requires_solve=saved.get('status') != 'optimal', source_revision=saved.get('model_revision'))
        else:
            current.update(status='stale', previous_objective=saved.get('objective'))
        if model.verified is not None:
            model.verified[run] = current['status']
    return current


def register(api):
    ws = api.workspace

    @api.tool
    def run_manifest(run: str, solver: str = 'cbc') -> api.Result:
        """Build or load the reproducibility manifest for a run: fingerprints, scenario order, solver, status, and objective."""
        if solver not in ('cbc', 'glpk'):
            raise ValueError("solver must be 'cbc' or 'glpk'")
        return current_manifest(ws.model(), run, ws.revision, solver)

    def resolve_workspace():
        try:
            session_id = api.session_id()
        except Exception:
            session_id = None
        workspace = api.sessions.get(session_id) if session_id else api.sessions.get(None)
        if workspace is None:
            workspace = Workspace()
            workspace.catalogs = api.profile.catalogs
        return workspace

    @contextmanager
    def use_workspace():
        workspace = resolve_workspace()
        token = api.current.set(workspace)
        try:
            yield workspace
        finally:
            api.current.reset(token)

    @api.server.resource('muio://model/summary', mime_type='application/json',
                         description='Compact MUIO model summary for the current chat workspace')
    def model_summary_resource():
        with use_workspace() as workspace:
            model = workspace.model()
            config = model.config
            years = [int(year) for year in config.get('osy-years', [])]
            return {
                'name': config.get('osy-casename'), 'description': config.get('osy-desc', ''),
                'version': str(config.get('osy-version', '')), 'currency': config.get('osy-currency'),
                'revision': workspace.revision, 'horizon': [min(years), max(years)] if years else [],
                'counts': {
                    'technologies': len(config.get('osy-tech', [])),
                    'commodities': len(config.get('osy-comm', [])),
                    'emissions': len(config.get('osy-emis', [])),
                    'storage': len(config.get('osy-stg', [])),
                    'constraints': len(config.get('osy-constraints', [])),
                    'scenarios': len(config.get('osy-scenarios', [])),
                    'timeslices': len(config.get('osy-ts', [])),
                    'years': len(years),
                },
                'runs': list(model.runs.keys()),
                'scenarios': [item.get('ScenarioId') for item in config.get('osy-scenarios', [])],
            }

    @api.server.resource('muio://model/configuration', mime_type='application/json',
                         description='Model properties and set sizes')
    def model_configuration_resource():
        with use_workspace() as workspace:
            config = workspace.model().config
            sets = {key: len(value) for key, value in config.items() if isinstance(value, list)}
            return {'properties': {key: value for key, value in config.items() if key not in sets}, 'sets': sets}

    @api.server.resource('muio://model/technologies', mime_type='application/json',
                         description='Technology set for the current model')
    def model_technologies_resource():
        with use_workspace() as workspace:
            return workspace.model().config.get('osy-tech', [])

    @api.server.resource('muio://model/scenarios', mime_type='application/json',
                         description='Scenario set for the current model')
    def model_scenarios_resource():
        with use_workspace() as workspace:
            return workspace.model().config.get('osy-scenarios', [])

    @api.server.resource('muio://workspace/history', mime_type='application/json',
                         description='Persistent checkpoints, workspaces, and experiments')
    def workspace_history_resource():
        with use_workspace() as workspace:
            return history_entries(workspace)

    @api.server.resource('muio://documentation', mime_type='text/markdown',
                         description='MUIO bridge README')
    def documentation_resource():
        return (ROOT / 'bridge/README.md').read_text(encoding='utf-8')[:30000]

    @api.server.resource('muio://parameters/{parameter}', mime_type='application/json',
                         description='Parameter metadata by exact ID')
    def parameter_resource(parameter: str):
        from intelligence import resolve_parameter
        with use_workspace() as workspace:
            model = workspace.model()
            group, entry = resolve_parameter(api, parameter)
            _, _, rows = api.grid(model, entry['id'], 'SC_0')
            columns = api.editable(rows[0]) if rows else []
            populated = sum(isinstance(row.get(column), (int, float)) for row in rows for column in columns)
            return {'id': entry['id'], 'name': entry.get('name'), 'value': entry.get('value'), 'group': group,
                    'default': entry.get('default'), 'dimensions': entry.get('setrelation', []),
                    'unit_rule': entry.get('unitRule', {}), 'row_count': len(rows), 'populated_cells': populated}

    @api.server.resource('muio://runs/{run}/results', mime_type='application/json',
                         description='Saved objective and available result variables for a run')
    def run_results_resource(run: str):
        with use_workspace() as workspace:
            model = workspace.model()
            model.run_path(run)
            state = current_manifest(model, run, workspace.revision)
            variables = {v for r, v in model.result_index() if r == run and state['status'] != 'stale'}
            objective = state['objective']
            try:
                if 'OV' in variables:
                    objective = model.result(run, 'OV')[0].get('ObjectiveValue')
            except Exception:
                pass
            return {'run': run, 'status': state['status'], 'objective': objective, 'variables': sorted(variables)}

    @api.server.resource('muio://runs/{run}/validation', mime_type='application/json',
                         description='MUIO ten-check validation regenerated on a disposable copy')
    def run_validation_resource(run: str):
        import re as _re
        with use_workspace() as workspace:
            with api.app.app_context():
                with workspace.stage(discard=True, inputs_only=True) as staged:
                    report = api.generate_data(staged, run).validateInputs(run)
                    text = _re.sub('<[^>]+>', '', report['msg'])
                    checks = _re.findall(r'CHECK (\d+): (Success|Error)', text)
                    failed = [int(number) for number, status in checks if status == 'Error']
                    return {'run': run, 'valid': report.get('status_code') == 'success' and not failed and len(checks) == 10,
                            'failed_checks': failed, 'report': text[:8000]}

    @api.server.prompt()
    def explain_model(detail: str = 'summary'):
        """Explain the current MUIO model and its main assumptions."""
        return [UserMessage(content=(
            f"Use inspect_model(detail='{detail}') first. Then summarize the model's purpose, horizon, "
            'technologies, commodities, scenarios, storage, constraints, and available results. '
            'Use search_parameters/describe_parameter and effective_parameter for important assumptions; do not guess IDs.'))]

    @api.server.prompt()
    def audit_model(run: str = 'REF'):
        """Audit a MUIO run for validation and modeling diagnostics."""
        return [UserMessage(content=(
            f"Open the intended model if needed, then validate run '{run}', call diagnose_model(run='{run}', level='comprehensive'), "
            'and summarize confirmed issues separately from potential causes. Read parameter grids only where a finding requires it.'))]

    @api.server.prompt()
    def compare_scenarios(left: str = 'REF', right: str = 'RETRG'):
        """Compare two MUIO runs with installed capacity, emissions, generation, and system cost."""
        return [UserMessage(content=(
            f"Call compare_results(left='{left}', right='{right}', metrics=['system_cost','emissions','installed_capacity','generation'], years=[2030,2035]) "
            'using years inside the model horizon. Report absolute and percentage changes and flag missing values.'))]

    @api.server.prompt()
    def investigate_infeasibility(run: str = 'REF'):
        """Investigate possible infeasibility causes in a MUIO run."""
        return [UserMessage(content=(
            f"Call diagnose_infeasibility(run='{run}') and validate(run='{run}'). Separate confirmed input conflicts from potential causes, "
            'explain the affected dimensions/years, and use read_text artifact=report only if a solve has been run.'))]

    @api.server.prompt()
    def perform_sensitivity_analysis(run: str = 'REF'):
        """Plan and run a reproducible sensitivity analysis."""
        return [UserMessage(content=(
            f"For run '{run}', first use inspect_model and search_parameters/describe_parameter to resolve exact IDs. "
            'Preview the experiment with sensitivity_analysis preview=true, checkpoint before persistent changes, '
            'then run isolated trials and report the experiment ID, metric definition, and failed trials.'))]

    @api.server.prompt()
    def prepare_research_report(runs: str = 'REF,RETRG'):
        """Prepare a reproducible MUIO research report."""
        return [UserMessage(content=(
            f"Export a report for runs {runs} with export_report formats xlsx, docx, pdf, csv, md, json, and html. "
            'Include the model revision, scenario order, parameter differences, validation, solver/manifest data, and data provenance in the summary.'))]

    @api.server.prompt()
    def evaluate_renewable_target(run: str = 'REF', target: str = '0.5'):
        """Evaluate a minimum renewable activity share with explicit technology classifications."""
        return [UserMessage(content=(
            f"For run '{run}', identify the dedicated inequality constraint and explicit renewable/nonrenewable TechIds. "
            f"Preview and then sweep RenewableShare values around {target} with sensitivity_analysis, or use find_break_even. "
            'Report the constraint members and metric formula; never invent a renewable classification.'))]
