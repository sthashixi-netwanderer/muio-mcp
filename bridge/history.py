"""Immutable checkpoints and experiment records in the user's XDG profile."""
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory

from workspace import LOCAL, Model, clone_file, label, move_new, read, write


def now():
    return datetime.now(timezone.utc).isoformat()


def folder(workspace, kind, key):
    if not re.fullmatch('[0-9a-f]{24}', key):
        raise ValueError('Invalid record ID')
    path = workspace.exchange / kind / key
    if path.is_symlink() or not (path / 'record.json').is_file():
        raise ValueError('Unknown record ID')
    return path


def record(workspace, kind, details, snapshot=False):
    model = workspace.model()
    key = token_hex(12)
    dest = workspace.exchange / kind
    dest.mkdir(parents=True, exist_ok=True)
    info = dict(details, id=key, created=now(), model=model.config['osy-casename'],
                 study_id=model.study_id, model_revision=workspace.revision)
    with TemporaryDirectory(dir=dest) as tmp:
        data = Path(tmp) / 'data'
        data.mkdir()
        if snapshot:
            shutil.copytree(model.path, data / 'model', copy_function=clone_file)
            write(data / 'catalogs.json', workspace.catalogs)
        write(data / 'record.json', info)
        move_new(data, dest / key)
    return info


def entries(workspace, kinds=('checkpoints', 'experiments', 'workspaces')):
    result = []
    for kind in kinds:
        for path in (workspace.exchange / kind).glob('*/record.json'):
            try:
                info = read(path)
            except Exception:
                continue
            result.append({key: info.get(key) for key in ('name', 'id', 'created', 'model', 'study_id', 'model_revision')} | {'kind': kind})
    return sorted(result, key=lambda entry: entry.get('created') or '', reverse=True)


def find_record(workspace, kind, name=None):
    matches = [entry for entry in entries(workspace, (kind,)) if entry.get('name') == name]
    if not matches:
        raise ValueError(f'Unknown {kind[:-1]} name')
    return matches[0]['id']


def restore_snapshot(workspace, kind, key, expected_revision=None):
    if workspace.current and expected_revision != workspace.revision:
        raise ValueError('Missing or stale revision')
    source = folder(workspace, kind, key)
    if read(source / 'catalogs.json') != workspace.catalogs:
        raise ValueError('Desktop catalogs changed since this snapshot')
    new = LOCAL / token_hex(12)
    try:
        shutil.copytree(source / 'model', new, symlinks=True, copy_function=clone_file)
        if any(path.is_symlink() for path in new.rglob('*')):
            raise ValueError('Unexpected symlink in snapshot')
        model = Model(new)
        workspace.adopt(new)
        return {'model': model.config['osy-casename'], 'restored': key}
    finally:
        if workspace.current != new:
            shutil.rmtree(new, ignore_errors=True)


def swap_revision(workspace, expected_revision):
    workspace.model(expected_revision)
    if not workspace.previous:
        raise ValueError('No previous revision available')
    workspace.current, workspace.previous = workspace.previous, workspace.current
    workspace.revision = token_hex(12)
    workspace.pending.clear()
    return {'model': workspace.model().config['osy-casename']}


def changes(a, b, path=''):
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(a.keys() | b.keys()):
            if k not in a or k not in b:
                yield {'field': f'{path}/{k}', 'change': 'added' if k in b else 'removed'}
            else:
                yield from changes(a[k], b[k], f'{path}/{k}')
    elif isinstance(a, list) and isinstance(b, list):
        for i in range(max(len(a), len(b))):
            yield from changes(a[i] if i < len(a) else None, b[i] if i < len(b) else None, f'{path}/{i}')
    elif a != b:
        yield dict(field=path, before=a, after=b)


def register(api):
    ws = api.workspace

    @api.tool
    def checkpoint(name: str, expected_revision: str) -> api.Result:
        """Save an immutable named copy including linked data and solver outputs for future sessions."""
        ws.model(expected_revision)
        return record(ws, 'checkpoints', {'name': label(name)}, snapshot=True)

    @api.tool
    def history(offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """List persistent checkpoints and experiment IDs across this local profile, newest first."""
        return api.page(entries(ws), offset, limit)

    @api.tool
    def restore_checkpoint(checkpoint_id: str | None = None, expected_revision: str | None = None,
                           name: str | None = None) -> api.Result:
        """Resume a checkpoint by ID or latest matching name, requiring the latest revision when replacing an open copy."""
        key = checkpoint_id or (find_record(ws, 'checkpoints', name) if name else None)
        if not key:
            raise ValueError('Supply checkpoint_id or name')
        return restore_snapshot(ws, 'checkpoints', key, expected_revision)

    @api.tool
    def compare_checkpoint(checkpoint_id: str, offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Compare current input cells, configuration and run definitions against a saved checkpoint."""
        old = folder(ws, 'checkpoints', checkpoint_id) / 'model'
        current = ws.model().path
        files = {f.name for root in (old, current) for f in root.glob('*.json')}
        files.update(['view/resData.json', 'view/viewDefinitions.json'])
        rows = []
        for file in sorted(files):
            a, b = (read(root / file) if (root / file).is_file() else None for root in (old, current))
            rows.extend(changes(a, b, file))
        return api.page(rows, offset, limit)

    @api.tool
    def undo(expected_revision: str) -> api.Result:
        """Swap the current working copy with the previous revision. Repeat to redo."""
        return swap_revision(ws, expected_revision)

    @api.tool
    def create_checkpoint(name: str, expected_revision: str) -> api.Result:
        """Alias for checkpoint: save an immutable named persistent snapshot."""
        ws.model(expected_revision)
        return record(ws, 'checkpoints', {'name': label(name)}, snapshot=True)

    @api.tool
    def list_checkpoints(offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """List persistent checkpoints only, newest first."""
        return api.page(entries(ws, ('checkpoints',)), offset, limit)

    @api.tool
    def redo(expected_revision: str) -> api.Result:
        """Swap back after undo."""
        return swap_revision(ws, expected_revision)

    @api.tool
    def save_workspace(name: str, expected_revision: str) -> api.Result:
        """Persist the current working copy as a named resumable workspace."""
        ws.model(expected_revision)
        return record(ws, 'workspaces', {'name': label(name)}, snapshot=True)

    @api.tool
    def resume_workspace(name: str | None = None, workspace_id: str | None = None,
                         expected_revision: str | None = None) -> api.Result:
        """Resume a saved workspace by name or ID, requiring the latest revision when replacing an open copy."""
        key = workspace_id or (find_record(ws, 'workspaces', name) if name else None)
        if not key:
            raise ValueError('Supply name or workspace_id')
        result = restore_snapshot(ws, 'workspaces', key, expected_revision)
        info = read(folder(ws, 'workspaces', key) / 'record.json')
        result.update({'workspace_id': key, 'name': info.get('name')})
        return result
