"""MCP output contracts, operation semantics and local environment checks."""
import os
import platform
import shutil
from pathlib import Path
from typing import Any

from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, create_model

from bridge_platform import solver_version
from workspace import CATALOGS, publish_backend


class Response(BaseModel):
    model_config = ConfigDict(extra='allow')
    revision: str | None


class Page(Response):
    items: list[Any]
    total: int
    offset: int
    next_offset: int | None


class SolverResult(Response):
    run: str
    solver: str
    objective: float
    regenerated: bool
    tables: bool
    manifest: dict[str, Any]


class ValidationResult(Response):
    valid: bool
    failed_checks: list[int]
    report: str


class ModelSummary(Response):
    name: str
    horizon: list[int]
    counts: dict[str, int]
    runs: list[str]
    scenarios: list[str]
    data_quality: dict[str, Any]


class ParameterDescription(Response):
    id: str
    name: str
    group: str
    dimensions: list[str]
    unit: str | None
    row_count: int
    columns: list[str]


class ReportManifest(Response):
    files: list[str]
    observations: int
    payload: dict[str, Any]


class RunManifest(Response):
    status: str
    objective: float | None
    requires_solve: bool
    fingerprints: dict[str, str | None]
    scenario_order: list[str]
    solver_version: str | None


class EditSummary(Response):
    changed: bool
    updated: int
    affected_runs: list[str]


class Health(Response):
    muio_version: str
    platform: str
    architecture: str
    profile: str
    exclusive_publish: bool
    consent_backend: str | None
    python: str
    solvers: dict[str, dict[str, Any]]
    catalogs: dict[str, int]
    disk: dict[str, int]


class JobResult(Response):
    job_id: str
    status: str
    results: list[dict]
    progress: dict[str, int]
    source_revision: str


class ExperimentResult(Response):
    # A tool can return a preview, a submitted job or the final trial page.
    # Keep absent keys absent for clients which branch on field presence.
    solver: str
    job_id: str | None = Field(None, exclude_if=lambda v: v is None)
    id: str | None = Field(None, exclude_if=lambda v: v is None)
    planned_solves: int | None = Field(None, exclude_if=lambda v: v is None)
    items: list[dict] | None = Field(None, exclude_if=lambda v: v is None)
    summary: dict | None = Field(None, exclude_if=lambda v: v is None)


class Configuration(Response):
    properties: dict | None = Field(None, exclude_if=lambda v: v is None)
    sets: dict[str, int] | None = Field(None, exclude_if=lambda v: v is None)
    items: list | None = Field(None, exclude_if=lambda v: v is None)


# Small responses share the same envelope. Validate required fields and
# preserve extra detail (including fields specific to individual operations).
FIELDS = {
    'export_research_package': dict(package_id=str, directory=str, files=int, manifest_sha256=str),
    'verify_research_package': dict(package_id=str, valid=bool, mismatches=list[str]),
    'branch_scenario': dict(run=str, scenario_id=str, active=list[str]),
    'merge_scenarios': dict(run=str, conflicts=int, applied=bool),
    'solver_diagnostics': dict(run=str, agree=bool, solvers=dict, constraints=int, binding=int),
    'decision_analysis': dict(items=list[dict], evpi=float, unit=str),
    'global_sensitivity': dict(method=str, solver=str),
    'preview_calibration': dict(run=str, planned_solves=int, initial=list[float]),
    'run_calibration': dict(run=str, calibration_id=str, baseline=dict, best=dict, changes=list[dict]),
    'calibration_results': dict(run=str, calibration_id=str, best=dict, changes=list[dict]),
    'apply_calibration': dict(run=str, changed=bool, updated=int, affected_runs=list[str]),
    'project_finance': dict(npv=float, unit=str, irr=float | None),
    'scenario_costs': dict(items=list[dict], unit=str),
    'compare_datasets': dict(items=list[dict]),
    'dataset_quality': dict(dataset_id=str, missing_years=list),
    'inventory': dict(actions=list[dict], grids=dict, unmapped_routes=list[str]),
    'status': dict(open_model=dict | None, sessions=list[dict], disk=dict[str, int]),
    'create_model': dict(model=str, run=str),
    'close_model': dict(closed=bool),
    'describe_model': dict(description=str, changed=bool),
    'add_scenario': dict(scenario_id=str),
    'set_run': dict(run=str, active=list[str], changed=bool, outputs_cleared=bool),
    'connect_technology': dict(rows=int), 'extend_years': dict(end_year=int),
    'configure_timeslices': dict(timeslices=int, review=list[str]),
    'explain_override': dict(run=str, parameter=str, row=int, column=str, chain=list[dict]),
    'generate': dict(bytes=int, sha256=str, changed=bool),
    'read_text': dict(file=str, text=str, next_offset=int | None),
    'batch_solve': dict(items=list[dict]),
    'compare_runs': dict(left=float, right=float, delta=float),
    'save_view': dict(view_id=str), 'energy_network': dict(mermaid=str),
    'experiment_statistics': dict(experiment_id=str, successful=int, failed=int, percentiles=dict, sensitivity=list[dict]),
    'abatement_cost': dict(abatement_cost=float | None, unit=str, avoided_emissions=float),
    'levelized_cost': dict(indicator=str, commodity=str, value=float | None, unit=str),
    'pareto_frontier': dict(items=list[dict], frontier=list[str], emission=str),
    'preview_policy': dict(policy_id=str, changes=list[dict], affected=int, affected_runs=list[str]),
    'data_sources': {'api.worldbank.org': dict, 'ourworldindata.org': dict, 'www.imf.org': dict, 'ec.europa.eu': dict},
    'preview_source': dict(request_id=str, url=str, publisher=str, unit=str, consent_required=bool),
    'preview_import': dict(id=str, changes=list[dict], target_unit=str, multiplier=float),
    'apply_import': dict(updated=int, affected_runs=list[str], source=dict),
}
for names, fields in [
    ('open_model import_backup', dict(model=str, runs=int)),
    ('restore_checkpoint resume_workspace', dict(model=str, restored=str)),
    ('undo redo', dict(model=str)),
    ('publish export_backup', dict(saved=str)),
    ('add_commodity add_storage add_technology add_emission add_constraint clone_technology', dict(id=str, code=str)),
    ('checkpoint create_checkpoint save_workspace', dict(id=str, name=str, model=str, created=str)),
    ('export_dashboard export_experiment_figure export_research_figure', dict(files=list[str], uri=str, bytes=int)),
    ('stage_values retrieve_data', dict(id=str, observations=dict, unit=str, publisher=str)),
]:
    FIELDS.update(dict.fromkeys(names.split(), fields))

MODELS = {name: create_model(name.title().replace('_', '') + 'Result', __base__=Response,
                             **{key: (kind, ...) for key, kind in fields.items()})
          for name, fields in FIELDS.items()}
MODELS.update(solve=SolverResult, validate=ValidationResult, inspect_model=ModelSummary,
              describe_parameter=ParameterDescription, export_report=ReportManifest,
              run_manifest=RunManifest, system_health=Health, configuration=Configuration)
MODELS.update(dict.fromkeys('transform_parameter batch_edit edit_parameter apply_policy'.split(), EditSummary))
MODELS.update(dict.fromkeys('submit_solve solve_batch job_status pause_job resume_job retry_job cancel_job'.split(), JobResult))
MODELS.update(dict.fromkeys('sensitivity_analysis monte_carlo find_break_even pareto_sweep adaptive_pareto'.split(), ExperimentResult))


PAGES = set('''list_models list_backups list_runs metadata parameter results views search_data_sources nexus_analysis
search_parameters search_entities effective_parameter diff_runs diff_scenarios
compare_results query_results diagnose diagnose_model diagnose_infeasibility
history compare_checkpoint list_checkpoints provenance job_logs job_trials list_jobs experiment
assess_model_quality policy_changes policy_history historical_calibration economic_breakdown
energy_balance renewable_share emission_intensity capacity_mix generation_mix
technology_cost marginal_analysis energy_dependency stranded_capacity technology_utilization'''.split())

READS = (PAGES - {'list_jobs', 'job_logs', 'job_trials'}) | set('''status inventory configuration inspect_model describe_parameter
explain_override read_text validate compare_runs abatement_cost run_manifest preview_calibration calibration_results
project_finance scenario_costs compare_datasets dataset_quality verify_research_package decision_analysis
energy_network data_sources system_health levelized_cost pareto_frontier experiment_statistics'''.split())

DESTRUCTIVE = set('''close_model restore_checkpoint resume_workspace configure_timeslices
edit_parameter transform_parameter batch_edit apply_import apply_calibration set_run generate solve batch_solve
undo redo cancel_job add_technology add_commodity add_storage add_emission add_constraint
connect_technology extend_years clone_technology describe_model apply_policy retry_job'''.split())


def annotations(name):
    read = name in READS
    return ToolAnnotations(readOnlyHint=read, destructiveHint=name in DESTRUCTIVE,
                           idempotentHint=read, openWorldHint=name == 'retrieve_data')


def output_model(name):
    return Page if name in PAGES else MODELS[name]


def disk_usage(ws):
    size = sum(p.stat().st_size for p in ws.current.rglob('*') if p.is_file()) if ws.current else 0
    return {'working_bytes': size, 'free_bytes': shutil.disk_usage(Path.cwd()).free}


def register(api):
    @api.tool
    def system_health() -> api.Result:
        """Check local solver versions, catalogs, working disk space and desktop/report dependencies offline."""
        ws = api.workspace
        from sources import consent_backend
        dialog = consent_backend()
        solvers = {solver: {'available': bool(shutil.which(cmd)), 'path': shutil.which(cmd), 'version': solver_version(solver)}
                   for solver, cmd in [('cbc', 'cbc'), ('glpk', 'glpsol')]}
        return {'muio_version': '5.7', 'python': platform.python_version(), 'platform': platform.system(),
                'architecture': platform.machine(), 'profile': str(ws.home), 'exclusive_publish': bool(publish_backend()),
                'consent_backend': dialog,
                'solvers': solvers, 'catalogs': {k: sum(map(len, ws.catalogs[k].values())) for k in CATALOGS},
                'disk': disk_usage(ws), 'desktop_initialized': ws.store.is_dir(),
                'reports': {kind: bool(shutil.which(tool + 'craft-cli'))
                            for kind, tool in [('xlsx', 'grid'), ('docx', 'word'), ('pdf', 'pdf')]},
                'consent_dependencies_present': bool(dialog and (dialog != 'zenity' or
                                                     os.getenv('DISPLAY') or os.getenv('WAYLAND_DISPLAY')))}
