"""One temporary WebAPP per stdio process with separate working copies for each chat."""
import ctypes
import hashlib
import json
import os
import platform
import re
import shutil
import tempfile
import zipfile
from contextlib import contextmanager
from copy import deepcopy
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from secrets import token_hex


ROOT = Path(__file__).resolve().parents[1]
LOCAL = Path('WebAPP/DataStorage')
CATALOGS = ('Parameters', 'Variables', 'Duals', 'Indicators')


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def write(path, data):
    path.write_text(json.dumps(data, allow_nan=False, indent=2), encoding='utf-8')


def grid_files(folder):
    # Windows globs also match resData.json, which contains run metadata.
    return (p for p in folder.glob('R*.json') if p.name.startswith('R') and p.name.endswith('.json'))


def clone_file(source, destination):
    """Use filesystem copy-on-write where available; never share writable inodes."""
    if platform.system() == 'Linux' and os.stat(source).st_size >= 128 * 1024:
        import fcntl
        try:
            with open(source, 'rb') as src, open(destination, 'xb') as dst:
                fcntl.ioctl(dst, 0x40049409, src.fileno())  # Linux FICLONE
        except OSError:
            pass  # Includes cross-filesystem copies and unsupported filesystems.
        else:
            shutil.copystat(source, destination)
            return destination
    return shutil.copy2(source, destination)


def copy_inputs(source_path, dest_path):
    """Make an isolated, runnable study without old solver data or result tables."""
    def skip(directory, names):
        if Path(directory) == source_path:
            return {'res', 'export.csv'}
        if Path(directory) == source_path / 'view':
            return {name for name in names if name.startswith('R') and name.endswith('.json')}
        return set()

    shutil.copytree(source_path, dest_path, ignore=skip, copy_function=clone_file)
    model = Model(dest_path)
    for run, info in model.runs.items():
        (model.run_path(run) / 'csv').mkdir(parents=True)
        info['Runtime'] = ''
    model.save_config()


@lru_cache(maxsize=24)
def _cached_table(stamp):
    return read(stamp[0])


def _table(stamp):
    # Large pivots can occupy several times their serialized size in memory.
    return _cached_table(stamp) if stamp[3] <= 2 * 1024 * 1024 else read(stamp[0])


@lru_cache(maxsize=12)
def _result_index(stamps):
    index = {}
    for stamp in stamps:
        for variable, runs in _table(stamp).items():
            for run in runs:
                index.setdefault((run, variable), []).append(stamp)
    return index


def study_id(path):
    identity = path / 'study-id.txt'
    if identity.is_file():
        value = identity.read_text().strip()
        if not re.fullmatch('[0-9a-f]{32}', value):
            raise ValueError('Invalid study identifier')
        return value
    return None


def label(name):
    if (not re.fullmatch(r'[\w][\w .()-]{0,95}', name) or name.endswith((' ', '.'))
            or PureWindowsPath(name).is_reserved()):
        raise ValueError('Use a simple model, backup or run name without path separators')
    return name


def desktop_name(name):
    label(name)
    if not re.fullmatch(r'[A-Za-z0-9_ -]+', name):
        raise ValueError('Use letters A-Z, numbers, spaces, underscores or hyphens for desktop names')


def unique(items, key):
    keys = [item[key] for item in items]
    if len(set(keys)) != len(keys):
        raise ValueError(f'Ambiguous {key}')
    return dict(zip(keys, items))


def publish_backend():
    if os.name == 'nt':
        return 'windows'
    libc = ctypes.CDLL(None)
    if platform.system() == 'Darwin' and hasattr(libc, 'renamex_np'):
        return 'renamex_np'
    if platform.system() == 'Linux' and hasattr(libc, 'renameat2'):
        return 'renameat2'
    return None


def move_new(source, destination):
    # No check-then-rename: a concurrent publisher must never be overwritten.
    backend = publish_backend()
    if backend == 'windows':
        return os.rename(source, destination)  # fails on existing destinations on Windows
    if not backend:
        raise OSError('This platform lacks atomic no-replace publication')
    rename = getattr(ctypes.CDLL(None, use_errno=True), backend)
    src, dst = os.fsencode(source), os.fsencode(destination)
    rc = (rename(src, dst, 4) if backend == 'renamex_np'  # Darwin RENAME_EXCL
          else rename(-100, src, -100, dst, 1))  # Linux AT_FDCWD, RENAME_NOREPLACE
    if rc:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination.name)


def unpack(archive, folder):
    with zipfile.ZipFile(archive) as z:
        entries = z.infolist()
        if len(entries) > 20000 or sum(e.file_size for e in entries) > 1024 ** 3:
            raise ValueError('Backup exceeds the 1 GiB or 20,000 entry limit')
        roots = [Path(e.filename).parent for e in entries if Path(e.filename).name == 'genData.json']
        if len(roots) != 1 or roots[0].parent != LOCAL:
            raise ValueError('Expected one MUIO backup under WebAPP/DataStorage/<model>')
        label(roots[0].name)
        folder.mkdir()
        for entry in entries:
            member = Path(entry.filename)
            if ('..' in member.parts or '\\' in entry.filename or ':' in entry.filename or member.is_absolute()
                    or any(PureWindowsPath(part).is_reserved() or part.endswith((' ', '.')) for part in member.parts)):
                raise ValueError('Invalid backup member')
            if entry.is_dir():
                continue
            target = folder / member.relative_to(roots[0])
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(entry) as source, target.open('xb') as out:
                shutil.copyfileobj(source, out)


class Model:
    def __init__(self, path, verified=None):
        self.path = path
        # Only adopted snapshots are immutable. Staging copies are verified at solve time.
        self.verified = verified
        self.view = path / 'view'
        self.config = read(path / 'genData.json')
        self.study_id = study_id(path)
        self.scenarios = unique(self.config['osy-scenarios'], 'ScenarioId')
        self.run_data = read(self.view / 'resData.json')
        self.runs = unique(self.run_data['osy-cases'], 'Case')
        if len({run.casefold() for run in self.runs}) != len(self.runs):
            raise ValueError('Run names must be distinct on case-insensitive filesystems')
        for run, data in self.runs.items():
            label(run)
            if unique(data['Scenarios'], 'ScenarioId').keys() - self.scenarios.keys():
                raise ValueError(f'Unknown scenario in {run}')

    def save_config(self):
        write(self.path / 'genData.json', self.config)
        self.run_data['osy-cases'] = list(self.runs.values())
        write(self.view / 'resData.json', self.run_data)

    def run_path(self, run):
        if run not in self.runs:
            raise ValueError('Unknown run. Use list_runs for exact names')
        return self.path / 'res' / run

    def invalidate(self, run=None):
        self.invalidate_runs(self.runs if run is None else [run])

    def invalidate_runs(self, runs):
        runs = set(runs)
        if not runs:
            return
        if runs - self.runs.keys():
            raise ValueError('Unknown run')
        # Include old CSV exports and orphaned result directories, e.g. demo REF2.
        all_runs = runs == self.runs.keys()
        targets = [self.path / 'res'] if all_runs else [self.run_path(name) for name in runs]
        for target in targets:
            if target.exists():
                shutil.rmtree(target)
        for name in runs:
            (self.run_path(name) / 'csv').mkdir(parents=True)
            self.runs[name]['Runtime'] = ''
        for file in grid_files(self.view):
            if all_runs:
                file.unlink()
            else:
                tables = read(file)
                for table in tables.values():
                    for name in runs:
                        table.pop(name, None)
                write(file, tables)
        (self.path / 'export.csv').unlink(missing_ok=True)
        self.save_config()

    def result_index(self):
        # Snapshots have distinct paths. Include file identity and timestamps for
        # rewrites within a staged solve and for desktop-originated tables.
        stamps = []
        for path in sorted(grid_files(self.view)):
            stat = path.stat()
            stamps.append((path.resolve(), stat.st_ino, stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns))
        return _result_index(tuple(stamps))

    def result_status(self, run):
        self.run_path(run)
        if self.verified is None or not (self.path / 'manifests' / f'{run}.json').is_file():
            return 'unverified'
        from bridge_platform import BridgeError, current_manifest
        if run not in self.verified:
            self.verified[run] = current_manifest(self, run, None)['status']
        if self.verified[run] == 'stale':
            raise BridgeError(f'Stale results for {run}. Solve again before using saved results.',
                              code='STALE_RESULTS', recommended_tool='solve')
        return self.verified[run]

    def result(self, run, variable):
        self.result_status(run)
        matches = self.result_index().get((run, variable), [])
        if len(matches) != 1:
            raise ValueError('Missing or ambiguous result. Check variable ID and solve the run first')
        return deepcopy(_table(matches[0])[variable][run])

    def pivot_hash(self, run):
        """Digest only this run's data; adjacent runs share the same pivot files."""
        digest = hashlib.sha256()
        paths = {stamp for (name, _), stamps in self.result_index().items() if name == run for stamp in stamps}
        for stamp in sorted(paths, key=lambda item: item[0].name):
            rows = {var: runs[run] for var, runs in _table(stamp).items() if run in runs}
            digest.update(json.dumps([stamp[0].name, rows], sort_keys=True, allow_nan=False).encode())
        return digest.hexdigest() if paths else None


class Workspace:
    def __init__(self):
        home = os.getenv('XDG_DATA_HOME')
        if not home:
            if platform.system() == 'Windows':
                home = os.getenv('LOCALAPPDATA') or Path.home() / 'AppData/Local'
            elif platform.system() == 'Darwin':
                home = Path.home() / 'Library/Application Support'
            else:
                home = Path.home() / '.local/share'
        self.home = Path(home).resolve() / 'muio'
        self.store = self.home / 'DataStorage'
        self.exchange = self.home / 'bridge'
        self.current = None
        self.revision = None
        self.previous = None
        self.pending = {}
        self._verified_snapshot = None

    def close(self):
        for folder in (self.previous, self.current):
            if folder:
                shutil.rmtree(folder, ignore_errors=True)
        self.current = self.previous = self.revision = None
        self.pending.clear()

    def prepare(self):
        LOCAL.mkdir(parents=True)
        solvers = Path('WebAPP/SOLVERs')
        solvers.mkdir()
        shutil.copyfile(ROOT / solvers / 'model.v.5.7.txt', solvers / 'model.v.5.7.txt')
        self.catalogs = {}
        for catalog in CATALOGS:
            file = f'{catalog}.json'
            path = self.store / file
            if not path.exists():
                path = ROOT / LOCAL / file
            self.catalogs[catalog] = read(path)
            shutil.copyfile(path, LOCAL / file)

    def model(self, expected=None):
        if not self.current:
            raise ValueError('Open or import a model first')
        if expected is not None and self.revision != expected:
            raise ValueError('stale revision. Read current data before editing')
        key = (self.current, self.revision)
        if self._verified_snapshot != key:
            self._verified_snapshot = key
            self._verified = {}
        return Model(self.current, self._verified)

    def adopt(self, folder):
        if study_id(folder) is None:
            (folder / 'study-id.txt').write_text(token_hex(16))
        if self.previous:
            shutil.rmtree(self.previous, ignore_errors=True)
        self.previous = self.current
        self.current = folder
        self.revision = token_hex(12)
        self.pending.clear()

    def load(self, name, backup=False):
        if self.current:
            raise ValueError('A model is open. Publish or export any work and use close_model first')
        label(name)
        case = LOCAL / token_hex(12)
        try:
            if backup:
                archive = self.exchange / f'{name}.zip'
                if archive.is_symlink() or not archive.is_file():
                    raise ValueError('Missing backup in muio/bridge')
                unpack(archive, case)
            else:
                source = self.store / name
                if source.is_symlink() or not source.is_dir():
                    raise ValueError('Unknown model')
                shutil.copytree(source, case, symlinks=True, copy_function=clone_file)
                if any(p.is_symlink() for p in case.rglob('*')):
                    raise ValueError('Model contains symbolic links')
            model = Model(case)
            if not model.study_id:
                # A legacy desktop study has no ID. Give successive snapshots of
                # this source the same lineage without writing to the source.
                origin = archive if backup else source
                key = f'{origin}:{origin.stat().st_ino}:{model.config.get("osy-date")}'
                (case / 'study-id.txt').write_text(hashlib.sha256(key.encode()).hexdigest()[:32])
            if str(model.config['osy-version']) != '5.7':
                raise ValueError('Open and migrate this model to MUIO 5.7 in the desktop first')
            read(model.view / 'viewDefinitions.json')['osy-views']
            for group, params in self.catalogs['Parameters'].items():
                if params:
                    grids = read(case / f'{group}.json')
                    for param in params:
                        if model.scenarios.keys() - grids[param['id']].keys():
                            raise ValueError(f'Missing scenario data in {group}')
            self.adopt(case)
            return {'model': model.config['osy-casename'], 'runs': len(model.runs)}
        finally:
            if self.current != case:
                shutil.rmtree(case, ignore_errors=True)

    @contextmanager
    def stage(self, expected=None, *, discard=False, inputs_only=False, omit_runs=()):
        source = self.model(expected)
        folder = LOCAL / token_hex(12)
        try:
            if inputs_only:
                copy_inputs(source.path, folder)
            else:
                def skip(directory, names):
                    return set(omit_runs) if Path(directory) == source.path / 'res' else set()
                shutil.copytree(source.path, folder, ignore=skip if omit_runs else None, copy_function=clone_file)
            yield Model(folder)
            if not discard:
                self.adopt(folder)
        finally:
            if self.current != folder:
                shutil.rmtree(folder, ignore_errors=True)

    def save(self, name, expected, backup=False):
        model = self.model(expected)
        desktop_name(name)
        destination = self.exchange if backup else self.store
        destination.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=self.home) as tmp:
            folder = Path(tmp) / name
            shutil.copytree(model.path, folder, copy_function=clone_file)
            model.config['osy-casename'] = name
            write(folder / 'genData.json', model.config)
            if backup:
                archive = Path(tmp) / f'{name}.zip'
                with zipfile.ZipFile(archive, 'x', zipfile.ZIP_DEFLATED) as z:
                    for p in folder.rglob('*'):
                        if p.is_file() and p.name != 'lp.lp':
                            z.write(p, LOCAL / name / p.relative_to(folder))
                folder = archive
            target = destination / folder.name
            move_new(folder, target)
        return {'saved': str(target)}
