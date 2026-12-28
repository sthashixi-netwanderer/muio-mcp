"""Export only selected current results and explicitly supported study inputs."""
import html
import re
import shutil
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from typing import Annotated

from pydantic import Field

import bridge_platform as platform
from reports import matching_experiments
from reproduce import checksums, digest, inspect
from workspace import LOCAL, ROOT, grid_files, move_new, read, write


def build(ws, model, dest, runs, experiment_ids, include_sources, assumptions):
    manifests = {r: platform.current_manifest(model, r, ws.revision) for r in runs}
    for run, item in manifests.items():
        if item['requires_solve'] or not item['fingerprints'].get('processed_sha256'):
            raise ValueError(f'Solve {run} again to record current solver inputs and results')
    records = matching_experiments(ws, model, manifests, experiment_ids)
    for name in ('model/view', 'methodology', 'experiments', 'data', 'results', 'reports'):
        (dest/name).mkdir(parents=True, exist_ok=True)
    for name in ['genData.json', 'study-id.txt', 'view/resData.json', 'view/viewDefinitions.json']:
        shutil.copyfile(model.path/name, dest/'model'/name)
    for group, entries in ws.catalogs['Parameters'].items():
        if entries:
            name = group + '.json'
            if Path(name).name != name:
                raise ValueError('Invalid catalog group')
            shutil.copyfile(model.path/name, dest/'model'/name)
    write(dest/'methodology/catalogs.json', ws.catalogs)
    shutil.copyfile(LOCAL.parent/'SOLVERs/model.v.5.7.txt', dest/'methodology/model.v.5.7.txt')
    for name in ('METRICS.md','POLICY.md','requirements.txt'):
        shutil.copyfile(ROOT/'bridge'/name, dest/'methodology'/name)
    (dest/'methodology/assumptions.md').write_text(assumptions or 'No additional assumptions supplied.')
    shutil.copyfile(ROOT/'bridge/reproduce.py', dest/'reproduce.py')
    for rec in records:
        write(dest/'experiments'/f"{rec['id']}.json", rec)
    provenance = model.path/'provenance.json'
    entries = read(provenance) if provenance.exists() else []
    citations = [{k: item['source'].get(k) for k in ('publisher','citation','url','unit')} for item in entries]
    write(dest/'data/citations.json', citations)
    if include_sources:
        for name in ('provenance.json', 'calibration_history.json', 'policy_history.json'):
            if (model.path/name).exists():
                shutil.copyfile(model.path/name, dest/'data'/name)
    rows = []
    for i, (run, manifest) in enumerate(manifests.items()):
        folder = dest/'results'/str(i)
        folder.mkdir()
        for name in ('data.txt','data_processed.txt','results.txt'):
            shutil.copyfile(model.run_path(run)/name, folder/name)
        write(folder/'manifest.json', manifest['saved_manifest'])
        csv_dir = model.run_path(run)/'csv'
        (folder/'csv').mkdir()
        for path in csv_dir.glob('*.csv'):
            shutil.copyfile(path, folder/'csv'/path.name)
        rows.append({k:manifest[k] for k in ('run','solver','solver_version','objective','scenario_order','fingerprints')})
    for path in grid_files(model.view):
        selected = {key:{r:data[r] for r in runs if r in data} for key,data in read(path).items()}
        if any(selected.values()):
            write(dest/'model/view'/path.name, selected)
    table = ''.join(f"<tr><td>{html.escape(r['run'])}</td><td>{r['solver']}</td><td>{r['objective']}</td>"
                    f"<td>{r['objective']-rows[0]['objective']:.8g}</td></tr>" for r in rows)
    (dest/'reports/comparison.html').write_text('<!doctype html><meta charset="utf-8"><title>Study outcomes</title>'
        '<h1>Full-horizon model objectives</h1><table><tr><th>Run</th><th>Solver</th><th>Objective</th>'
        '<th>Change vs first run</th></tr>' + table + '</table><p>Millions of model currency. Check scenario assumptions before comparing.</p>')
    (dest/'README.md').write_text('''# MUIO 5.7 research package

Keep the manifest SHA-256 separately. On a trusted copy, run `python3 -B reproduce.py --manifest-sha256 HASH`
to verify files and add `--solve` to regenerate each LP from its processed input, solve it with the recorded
backend and compare the optimal objective (relative tolerance 1e-8, absolute 1e-6). Requires Python 3.11+,
glpsol and, for CBC runs, cbc on PATH. Match versions in study_manifest.json. No packages are installed.
Alternative optima may have different dispatch. This check does not regenerate inputs from the desktop grids,
rerun experiments or establish model validity. Review reports/comparison.html and methodology/assumptions.md.
The model contains all input scenarios, descriptions and applied values. Check licenses and confidentiality
before redistribution. Only selected runs have result artifacts. Experiments are archived as records.
''')
    info = dict(version=1, created=platform.now(), study_id=model.study_id, source_revision=ws.revision,
                runs=rows, source_records_included=include_sources, experiments=[rec['id'] for rec in records],
                glpk_version=platform.solver_version('glpk'), files=checksums(dest))
    write(dest/'study_manifest.json', info)
    return info


def register(api):
    ws = api.workspace

    @api.tool
    def export_research_package(runs: Annotated[list[str], Field(min_length=1,max_length=25)], expected_revision: str,
                                experiment_ids: list[str] | None = None, include_sources: bool = False,
                                assumptions: Annotated[str, Field(max_length=12000)] = '') -> api.Result:
        """Export a local study directory with all input grids, selected current results, matching experiments, citations, checksums and offline replay. Raw provenance and audit histories are opt-in. Review sensitive values before sharing."""
        model = ws.model(expected_revision)
        if len(set(runs)) != len(runs):
            raise ValueError('Choose distinct runs')
        root = ws.exchange/'packages'
        if root.is_symlink():
            raise ValueError('Require a local packages directory')
        root.mkdir(parents=True, exist_ok=True)
        key = token_hex(12)
        with TemporaryDirectory(dir=root) as tmp:
            staged = Path(tmp)/'package'
            info = build(ws, model, staged, runs, experiment_ids, include_sources, assumptions)
            sha = digest(staged/'study_manifest.json')
            move_new(staged, root/key)
        return dict(package_id=key, directory=str(root/key), files=len(info['files'])+1, manifest_sha256=sha,
                    experiments=info['experiments'], source_records_included=include_sources)

    @api.tool
    def verify_research_package(package_id: str, manifest_sha256: str | None = None) -> api.Result:
        """Check every package member against the manifest and optionally a separately saved digest. Never executes packaged code."""
        root = ws.exchange/'packages'
        if not re.fullmatch('[a-f0-9]{24}', package_id) or root.is_symlink() or (root/package_id).is_symlink():
            raise ValueError('Invalid package ID')
        info, errors = inspect(root/package_id, manifest_sha256)
        return dict(package_id=package_id, valid=not errors, mismatches=errors[:100], mismatch_count=len(errors),
                    checked=len(info['files']), manifest_checked=bool(manifest_sha256))
