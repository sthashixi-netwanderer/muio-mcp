"""Background solves and resumable studies over isolated model inputs."""
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from copy import copy
from datetime import datetime, timezone
from secrets import token_hex
from typing import Annotated

import workspace
from bridge_platform import BridgeError, canonical_hash, file_hash, now, solver_version
from job_store import ACTIVE, STOP, Job, StopRequested, bounded_page, claim, log, measure
from workspace import LOCAL


MAX_WORKERS = 2
_pending = queue.SimpleQueue()
_pool_lock = threading.Lock()
_workers = []
logger = logging.getLogger('muio.bridge.jobs')


def _public(record):
    # Trial history has its own paged tool. Keep status small even at 500 samples.
    return {k: v for k, v in record.items() if k not in ('plan', 'trials', 'snapshot_hash')}


def _snapshot_hash(path, catalogs):
    # Refuse to mix observations from different input data or solver environments.
    files = {str(p.relative_to(path)): file_hash(p) for p in path.rglob('*') if p.is_file()}
    return canonical_hash([files, catalogs, file_hash(LOCAL.parent / 'SOLVERs/model.v.5.7.txt'), solver_version('cbc')])


def _solve(api, job, record):
    for run in record['runs']:
        job.begin(f"Solving {run} with {record['solver']}.")
        for attempt in range(record.get('max_retries', 0) + 1):
            try:
                result = api.solve_model(api.workspace.model(), run, record['solver'], revision=record['source_revision'])
                break
            except (OSError, subprocess.TimeoutExpired):
                if attempt == record['max_retries']:
                    raise
                with job.locked() as state:
                    if state['status'] in STOP:
                        raise StopRequested
                    state['retries'] += 1
                    log(state, f'Retrying {run} after transient failure.')
        job.checkpoint(result, f"Completed {run}: objective {result.get('objective')}.")


def _work(api, ws, job, lease):
    token = api.current.set(ws)
    outcome = {}
    try:
        with job.locked() as record:
            if record['status'] in STOP or record['status'] in ('paused', 'cancelled'):
                raise StopRequested
            record.update(status='running', started_at=now(), initial_completed=record['progress']['completed'])
            record['resources']['worker_pid'] = os.getpid()
        if record.get('engine') == 'detached':
            path = job.folder / 'inputs'
            verify(path, record, ws.catalogs)
            if record['kind'] == 'solve':
                ws.current = LOCAL / token_hex(12)
                workspace.copy_inputs(path, ws.current)
        with api.app.app_context():
            if record['kind'] == 'experiment':
                from experiments import run_background
                result = run_background(api, job, record)
                outcome.update(experiment_id=result['id'], summary=result['summary'])
            else:
                _solve(api, job, record)
    except StopRequested:
        pass
    except Exception as exc:
        outcome['error'] = str(exc)[:1800] or type(exc).__name__
        logger.exception('Job %s failed', job.folder.name)
    finally:
        api.current.reset(token)
        with job.locked(update=False) as record:
            status = STOP.get(record['status'], 'failed' if outcome.get('error') else 'completed')
            if record['status'] in ('paused', 'cancelled'):
                status = record['status']
            record.update(outcome, status=status, finished_at=now())
            if record['started_at']:
                measure(record)
            record['eta_seconds'] = 0 if status == 'completed' else None
            if status == 'completed':
                # Adaptive searches can terminate well before their upper bound.
                record['progress']['total'] = record['progress']['completed']
            log(record, f"Job {status}. {record.get('error') or ''}".rstrip())
            if record['kind'] == 'solve' or (status == 'completed' and not record['progress']['failed']):
                shutil.rmtree(ws.current, ignore_errors=True)
                if record.get('engine') == 'detached' and record['kind'] == 'solve':
                    shutil.rmtree(job.folder / 'inputs', ignore_errors=True)
            job.save(record)
            lease.close()  # Release under the record lock, before resume can observe the final state.


def _worker():
    while True:
        api, ws, job, lease, done = _pending.get()
        try:
            with lease:
                _work(api, ws, job, lease)
        except Exception:
            logger.exception('Could not persist job %s', job.folder.name)
        finally:
            done.set()


def capacity():
    try:
        affinity = getattr(os, 'sched_getaffinity', None)
        cpus = len(affinity(0)) if affinity else os.cpu_count() or 1
        return max(1, min(int(os.getenv('MUIO_JOB_WORKERS', '2')), 16, cpus))
    except (ValueError, OSError):
        return 1


def verify(path, record, catalogs):
    if not path.is_dir() or path.is_symlink() or any(p.is_symlink() for p in path.rglob('*')):
        raise ValueError('Missing or unsafe experiment snapshot')
    if record['snapshot_hash'] != _snapshot_hash(path, catalogs):
        raise ValueError('Job snapshot, catalogs, formulation or solver version changed')
    if 'glpk_version' in record and record['glpk_version'] != solver_version('glpk'):
        raise ValueError('GLPK version changed since the job was submitted')


def _failed_start(job, reason):
    with job.locked(update=False) as state:
        if state['status'] == 'queued' and state.get('engine') == 'detached':
            state.update(status='failed', finished_at=now(), error=f'Worker launch failed: {reason}'[:500])
            log(state, state['error'])
            job.save(state)
            if state['kind'] == 'solve':
                shutil.rmtree(job.folder / 'inputs', ignore_errors=True)
        return state


def _watch(child, ws, retry):
    # A Python import failure occurs after Popen returns, before drain can
    # claim a job. Give pending work one replacement, then surface the error.
    code = child.wait()
    if not code:
        return
    root = ws.exchange / 'jobs'
    if not root.is_dir():
        return
    reason = f'process exited with status {code}'
    if retry:
        try:
            dispatch(ws, retry=False)
            return
        except OSError as exc:
            reason = str(exc)
    with claim(root / 'dispatch.lock', block=True):
        for path in root.glob('slot-*.lock'):
            slot = claim(path)
            if slot is None:  # Another active worker can still drain this queue.
                return
            slot.close()
        for marker in root.glob('*/ready'):
            try:
                _failed_start(Job(ws, marker.parent.name), reason)
            except (OSError, BridgeError):
                logger.warning('Could not update job %s', marker.parent.name)


def _spawn(slot):
    args = [sys.executable, '-X', 'utf8', '-B', str(workspace.ROOT / 'bridge/server.py'), '--job-worker']
    streams = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=workspace.ROOT)
    if os.name != 'nt':
        return subprocess.Popen([*args, str(slot.fileno())], pass_fds=(slot.fileno(),), start_new_session=True, **streams)
    import msvcrt
    # Follow CPython's multiprocessing.popen_spawn_win32. The venv redirector
    # otherwise retains a second copy of the slot past the final queue scan.
    if sys.executable != sys._base_executable:
        args[0] = sys._base_executable
        streams['env'] = dict(os.environ, __PYVENV_LAUNCHER__=sys.executable)
    handle = msvcrt.get_osfhandle(slot.fileno())
    startup = subprocess.STARTUPINFO(lpAttributeList={'handle_list': [handle]})
    os.set_handle_inheritable(handle, True)
    try:
        return subprocess.Popen([*args, str(handle)], startupinfo=startup, close_fds=True,
                                creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP, **streams)
    finally:
        os.set_handle_inheritable(handle, False)


def dispatch(ws, retry=True):
    """Pass one locked profile slot to a new process. Existing workers drain the queue."""
    root = ws.exchange / 'jobs'
    with claim(root / 'dispatch.lock', block=True):
        if not any(root.glob('*/ready')):
            return
        for i in range(capacity()):
            slot = claim(root / f'slot-{i}.lock')
            if slot is None:
                continue
            with slot:
                child = _spawn(slot)
            # Resolve the context-local workspace before crossing the thread boundary.
            threading.Thread(target=_watch, args=(child, copy(ws), retry), daemon=True).start()
            return


def drain(api, slot_fd):
    if os.name == 'nt':
        import msvcrt
        os.set_handle_inheritable(slot_fd, False)
        slot_fd = msvcrt.open_osfhandle(slot_fd, os.O_RDWR | os.O_BINARY)
    root = api.profile.exchange / 'jobs'
    while True:
        selected = None
        scheduled = False
        # Serialize the final scan and slot release with submit. A job cannot
        # be stranded between the worker's empty scan and its exit.
        with claim(root / 'dispatch.lock', block=True):
            for marker in sorted(root.glob('*/ready'), key=lambda p: p.parent.name):
                try:
                    job = Job(api.profile, marker.parent.name)
                    with job.locked(update=False) as state:
                        if state['status'] != 'queued' or state.get('engine') != 'detached':
                            continue
                        if state.get('scheduled_at') and state['scheduled_at'] > now():
                            scheduled = True
                            continue
                        lease = job.claim()
                        if lease is not None:
                            state.update(status='running', started_at=now())
                            state['resources']['worker_pid'] = os.getpid()
                            job.save(state)
                            selected = job, state, lease
                            break
                except (KeyError, TypeError, ValueError, OSError):
                    continue
            if not selected and not scheduled:
                os.close(slot_fd)
                return
        if not selected:
            time.sleep(.5)
            continue
        job, state, lease = selected
        with lease:
            ws = copy(api.profile)
            ws.current, ws.revision, ws.pending = job.folder / 'inputs', state['source_revision'], {}
            _work(api, ws, job, lease)


def _enqueue(api, job, record, path):
    record.update(status='queued', started_at=None, finished_at=None, error=None, cancel_requested=False,
                  eta_seconds=None, resources=dict(max_workers=capacity(), snapshot_bytes=sum(
                      p.stat().st_size for p in path.rglob('*') if p.is_file()), free_bytes=shutil.disk_usage(path).free))
    record['attempt'] = record.get('attempt', 0) + 1
    log(record, f"Queued attempt {record['attempt']}.")
    if record.get('engine') == 'detached':
        job.save(record)
        return None
    # Embedders can provide their own in-memory solver callable.
    with _pool_lock:
        while len(_workers) < MAX_WORKERS:
            thread = threading.Thread(target=_worker, daemon=True, name=f'muio-job-{len(_workers)}')
            thread.start()
            _workers.append(thread)
    isolated = copy(api.current.get())
    isolated.current, isolated.revision = path, record['source_revision']
    isolated.previous, isolated.pending = None, {}
    lease = job.claim()
    if lease is None:
        raise BridgeError('Worker already active', code='JOB_BUSY', recommended_tool='job_status')
    done = threading.Event()
    try:
        job.save(record)
        _pending.put((api, isolated, job, lease, done))
    except Exception:
        lease.close()
        raise
    return done


def _start(ws, job, record, done, wait):
    if done is None:
        try:
            dispatch(ws)
        except OSError as exc:
            record = _failed_start(job, str(exc))
        if wait:
            while (state := job.read())['status'] in ACTIVE:
                time.sleep(.15)
            return _public(state)
    elif wait:
        done.wait()
        record = job.read()
    return _public(record)


def submit(api, ws, runs, expected_revision, solver, wait=False, *, plan=None, scheduled_at=None,
           max_retries=0, use_cache=False):
    if solver not in ('cbc', 'glpk'):
        raise ValueError("solver must be 'cbc' or 'glpk'")
    if not runs or len(runs) > 25 or len(set(runs)) != len(runs):
        raise ValueError('Supply 1-25 distinct runs')
    source = ws.model(expected_revision)
    detached = hasattr(api, 'profile')
    if scheduled_at is not None:
        dt = datetime.fromisoformat(scheduled_at)
        if not detached or dt.tzinfo is None or wait:
            raise ValueError('Use a timezone-aware schedule with wait=false on the stdio server')
        scheduled_at = dt.astimezone(timezone.utc).isoformat(timespec='microseconds')
    for run in runs:
        source.run_path(run)
    job = Job(ws, token_hex(12))
    job.folder.mkdir(parents=True, mode=0o700)
    record = {
        'job_id': job.folder.name, 'kind': 'experiment' if plan else 'solve', 'runs': list(runs), 'solver': solver,
        'model': source.config.get('osy-casename'), 'source_revision': expected_revision, 'study_id': source.study_id,
        'created_at': now(), 'results': [], 'logs': [], 'engine': 'detached' if detached else 'embedded',
        'scheduled_at': scheduled_at, 'max_retries': max_retries, 'retries': 0,
        'progress': {'completed': 0, 'failed': 0, 'total': plan['planned_solves'] if plan else len(runs)},
    }
    path = job.folder / 'inputs' if plan or detached else LOCAL / token_hex(12)
    try:
        workspace.copy_inputs(source.path, path)
        record['snapshot_hash'] = _snapshot_hash(path, ws.catalogs)
        record['glpk_version'] = solver_version('glpk')
        if not plan:
            key = canonical_hash([expected_revision, record['snapshot_hash'], runs, solver, record['glpk_version']])
            record['cache_key'] = key
            if use_cache and not scheduled_at:
                for file in job.folder.parent.glob('*/record.json'):
                    try:
                        prior = Job(ws, file.parent.name).read()
                    except (BridgeError, OSError):
                        continue
                    if prior.get('cache_key') == key and prior['status'] == 'completed':
                        record.update(results=prior['results'], progress=prior['progress'], cached_from=prior['job_id'],
                                      status='completed', started_at=now(), finished_at=now(), attempt=0)
                        log(record, 'Reused matching completed solve.')
                        job.save(record)
                        shutil.rmtree(path)
                        return _public(record)
        if plan:
            record.update(plan=plan, experiment_type=plan['type'], trials={})
            if plan['type'] == 'monte_carlo':
                record.update(seed=plan['options']['seed'], sampling=plan['options']['sampling'])
        done = _enqueue(api, job, record, path)
    except Exception:
        shutil.rmtree(path, ignore_errors=True)
        shutil.rmtree(job.folder, ignore_errors=True)
        raise
    return _start(ws, job, record, done, wait)


def _restart(api, job, wait, retry, automatic=False):
    with job.locked(update=False) as record:
        eligible = record['status'] in ('interrupted', 'paused', 'failed', 'cancelled')
        if automatic and (record['status'] != 'interrupted' or record.get('attempt', 0) >= 4):
            return
        if retry and record['status'] == 'completed' and record.get('progress', {}).get('failed'):
            eligible = True
        if record['kind'] != 'experiment' or not eligible:
            raise BridgeError('No stopped experiment to resume', code='JOB_NOT_RESUMABLE', recommended_tool='job_status')
        path = job.folder / 'inputs'
        verify(path, record, api.workspace.catalogs)
        record.pop('recovery_error', None)
        record['engine'] = 'detached' if hasattr(api, 'profile') else 'embedded'
        record['progress']['total'] = record['plan']['planned_solves']
        if retry:
            record['trials'] = {k: row for k, row in record['trials'].items() if 'error' not in row}
            record['progress'].update(completed=len(record['trials']), failed=0)
            record.pop('experiment_id', None)
            record.pop('summary', None)
        done = _enqueue(api, job, record, path)
    return _start(api.workspace, job, record, done, wait)


def recover(api):
    ws = api.current.get(None)
    if ws is None:
        return
    queued = 0
    for path in (ws.exchange / 'jobs').glob('*/record.json'):
        try:
            job = Job(ws, path.parent.name)
            state = job.read()
            if state.get('engine') == 'detached' and state['status'] == 'queued':
                job.mark_ready()
                queued += 1
            elif state['status'] == 'interrupted' and state.get('kind') == 'experiment' and hasattr(ws, 'catalogs'):
                try:
                    _restart(api, job, False, False, automatic=True)
                except ValueError as exc:
                    with job.locked() as record:
                        record['recovery_error'] = str(exc)
        except (KeyError, ValueError, TypeError, OSError):
            logger.warning('Skipped invalid job %s', path.parent.name)
    if hasattr(api, 'profile'):
        for _ in range(min(queued, capacity())):
            try:
                dispatch(ws)
            except OSError:
                logger.exception('Could not start worker during recovery; queued records retained')
                break


def register(api):
    ws = api.workspace
    if hasattr(api, 'profile'):
        token = api.current.set(api.profile)
        try:
            recover(api)
        finally:
            api.current.reset(token)
    else:
        recover(api)

    Retries = Annotated[int, api.Field(ge=0, le=3)]

    @api.tool
    def submit_solve(runs: Annotated[list[str], api.Field(min_length=1, max_length=25)], expected_revision: str,
                     solver: str = 'cbc', wait: bool = False, scheduled_at: str | None = None,
                     max_retries: Retries = 0, use_cache: bool = False) -> api.Result:
        """Submit detached CBC/GLPK solves. Optional timezone-aware ISO schedule, transient retries and same-revision cache."""
        return submit(api, ws, runs, expected_revision, solver, wait, scheduled_at=scheduled_at,
                      max_retries=max_retries, use_cache=use_cache)

    @api.tool
    def solve_batch(runs: Annotated[list[str], api.Field(min_length=1, max_length=25)], expected_revision: str,
                    solver: str = 'cbc', wait: bool = False, scheduled_at: str | None = None,
                    max_retries: Retries = 0, use_cache: bool = False) -> api.Result:
        """Submit a background batch solve and return its job record. Use wait=true to block until completion."""
        return submit(api, ws, runs, expected_revision, solver, wait, scheduled_at=scheduled_at,
                      max_retries=max_retries, use_cache=use_cache)

    @api.tool
    def list_jobs(offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """List persisted solve and experiment jobs for this local profile, newest first."""
        records = []
        for path in (ws.exchange / 'jobs').glob('*/record.json'):
            try:
                record = _public(Job(ws, path.parent.name).read())
            except (BridgeError, OSError):
                continue
            records.append(record)
        records.sort(key=lambda entry: entry.get('created_at') or '', reverse=True)
        return bounded_page(api, records, offset, limit)

    @api.tool
    def job_status(job_id: str) -> api.Result:
        """Read job progress, results, timestamps and errors. Use experiment_id for a finished study."""
        return _public(Job(ws, job_id).read())

    @api.tool
    def job_trials(job_id: str, offset: api.Offset = 0, limit: api.Limit = 25) -> api.Result:
        """Page persisted experiment trials in execution order, including partial studies and errors."""
        record = Job(ws, job_id).read()
        rows = sorted(record.get('trials', {}).values(), key=lambda row: row['trial'])
        return dict(bounded_page(api, rows, offset, limit), job_id=job_id, status=record['status'], seed=record.get('seed'))

    @api.tool
    def job_logs(job_id: str, offset: api.Offset = 0, limit: Annotated[int, api.Field(ge=1, le=200)] = 100) -> api.Result:
        """Return paged log lines for a background job."""
        record = Job(ws, job_id).read()
        page = bounded_page(api, record.get('logs', []), offset, limit, include_text=True)
        page.update({'job_id': job_id, 'status': record.get('status'), 'text': '\n'.join(page['items'])})
        return page

    @api.tool
    def cancel_job(job_id: str) -> api.Result:
        """Request cancellation across sessions. An active solve or trial finishes before stopping."""
        job = Job(ws, job_id)
        with job.locked() as record:
            if record['status'] not in ACTIVE | {'paused'}:
                raise BridgeError('Job is already finished', code='JOB_NOT_CANCELLABLE', recommended_tool='job_status')
            queued = record['status'] == 'queued' and record.get('engine') == 'detached'
            record['status'] = 'cancelled' if queued or record['status'] == 'paused' else 'cancelling'
            if queued and record['kind'] == 'solve':
                shutil.rmtree(job.folder / 'inputs', ignore_errors=True)
            record['cancel_requested'] = True
            log(record, 'Cancellation requested.')
        return _public(record)

    @api.tool
    def pause_job(job_id: str) -> api.Result:
        """Pause a background experiment after the current trial. Continue with resume_job."""
        with Job(ws, job_id).locked() as record:
            if record['kind'] != 'experiment' or record['status'] not in ('queued', 'running'):
                raise BridgeError('No active experiment to pause', code='JOB_NOT_PAUSABLE', recommended_tool='job_status')
            record['status'] = 'paused' if record['status'] == 'queued' and record.get('engine') == 'detached' else 'pausing'
            log(record, 'Pause requested.')
        return _public(record)

    @api.tool
    def resume_job(job_id: str, wait: bool = False) -> api.Result:
        """Continue a stopped experiment on its saved inputs. Reuse all recorded trials."""
        return _restart(api, Job(ws, job_id), wait, False)

    @api.tool
    def retry_job(job_id: str, wait: bool = False) -> api.Result:
        """Retry failed or unfinished experiment trials, retaining successful trials and the seed."""
        return _restart(api, Job(ws, job_id), wait, True)
