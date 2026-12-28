"""Cross-process job ownership and atomic progress updates for the Linux bridge."""
import fcntl
import json
import os
import re
import resource
import tempfile
from contextlib import contextmanager
from datetime import datetime

from bridge_platform import BridgeError, now


ACTIVE = {'queued', 'running', 'cancelling', 'pausing'}
STOP = {'cancelling': 'cancelled', 'pausing': 'paused'}


class StopRequested(Exception):
    """The worker reached a boundary where it can stop safely."""


def bounded_page(api, rows, offset, limit, *, metadata=None, include_text=False):
    """Leave room for the MCP envelope and any metadata alongside the page."""
    budget = 62000 - len(json.dumps(metadata or {}))
    if include_text:
        budget //= 2
    for i, row in enumerate(rows[offset:offset+limit]):
        budget -= len(json.dumps(row)) + 2
        if budget < 0:
            limit = max(1, i)
            break
    return api.page(rows, offset, limit)


def log(record, message):
    record.setdefault('logs', []).append(f'{now()} {message}')
    record['logs'] = record['logs'][-200:]


def unknown():
    return BridgeError('Unknown job ID', code='UNKNOWN_JOB', recommended_tool='list_jobs')


def claim(path, *, block=False):
    lease = os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), 'r+')
    try:
        fcntl.flock(lease, fcntl.LOCK_EX | (0 if block else fcntl.LOCK_NB))
        return lease
    except BlockingIOError:
        lease.close()
        return None
    except BaseException:
        lease.close()
        raise


def measure(record):
    info = resource.getrusage(resource.RUSAGE_SELF)
    record['resources']['peak_rss_kib'] = info.ru_maxrss
    elapsed = datetime.fromisoformat(now()) - datetime.fromisoformat(record['started_at'])
    record['elapsed_seconds'] = round(max(0, elapsed.total_seconds()), 3)
    progress = record['progress']
    count = progress['completed'] - record.get('initial_completed', 0)
    if count > 0:
        remaining = max(0, progress['total'] - progress['completed'])
        record['eta_seconds'] = round(record['elapsed_seconds'] * remaining / count, 2)


class Job:
    def __init__(self, workspace, job_id):
        if not re.fullmatch('[0-9a-f]{24}', job_id):
            raise unknown()
        self.folder = workspace.exchange / 'jobs' / job_id
        self.path = self.folder / 'record.json'
        self.ready = self.folder / 'ready'
        if self.folder.parent.is_symlink() or self.folder.is_symlink() or self.path.is_symlink():
            raise unknown()

    def claim(self):
        return claim(self.folder / 'owner.lock')

    def save(self, record):
        record['updated_at'] = now()
        with tempfile.NamedTemporaryFile(dir=self.folder, mode='w', encoding='utf-8', delete=False) as temp:
            try:
                json.dump(record, temp, allow_nan=False)
                temp.flush()
                os.fsync(temp.fileno())
                os.replace(temp.name, self.path)
            finally:
                if os.path.exists(temp.name):
                    os.unlink(temp.name)
        # The marker accelerates queue scans. The record is authoritative; a
        # reconnect also rebuilds missing markers after an interrupted write.
        if record['status'] == 'queued':
            self.mark_ready()
        else:
            self.ready.unlink(missing_ok=True)

    def mark_ready(self):
        os.close(os.open(self.ready, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600))

    @contextmanager
    def locked(self, *, update=True):
        # This short lock never spans a solve. Always read under it, so a worker
        # cannot overwrite another session's pause/cancel with stale state.
        if not self.path.is_file():
            raise unknown()
        with claim(self.folder / 'record.lock', block=True):
            try:
                record = json.loads(self.path.read_text(encoding='utf-8'))
            except (OSError, ValueError) as exc:
                raise unknown() from exc
            if not isinstance(record, dict) or record.get('job_id') != self.folder.name:
                raise unknown()
            # A durable queued record has no owner until a worker takes it.
            queued = record.get('status') == 'queued' and record.get('engine') == 'detached'
            if record.get('status') in ACTIVE and not queued:
                lease = self.claim()
                if lease is not None:
                    with lease:
                        record.update(status=STOP.get(record['status'], 'interrupted'), finished_at=now())
                        log(record, 'Worker exited before completion.')
                        self.save(record)
            yield record
            if update:
                self.save(record)

    def read(self):
        with self.locked(update=False) as record:
            return record

    def begin(self, message):
        with self.locked() as record:
            if record['status'] in STOP:
                raise StopRequested
            log(record, message)

    def checkpoint(self, result, message, *, trial=False):
        with self.locked() as record:
            if trial:
                record['trials'][str(result['trial'])] = result
                rows = record['trials'].values()
            else:
                record['results'].append(result)
                rows = record['results']
            record['progress'].update(completed=len(rows), failed=sum('error' in row for row in rows))
            measure(record)
            log(record, message)
        if record['status'] in STOP:
            raise StopRequested
