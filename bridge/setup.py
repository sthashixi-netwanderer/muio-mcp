"""Portable, checkout-local bootstrap. Only the Python standard library is needed."""
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
WIN = sys.platform == 'win32'
BASE = ROOT / ('.linux' if sys.platform.startswith('linux') else '.muio')
ENV = BASE / 'mcp-env'
BIN = ENV / ('Scripts' if WIN else 'bin')
PYTHON = BIN / ('python.exe' if WIN else 'python')


def launcher():
    if WIN:
        return dict(command=str(PYTHON), args=['-X', 'utf8', '-B', str(ROOT / 'bridge/server.py')])
    return dict(command=str(ROOT / 'bridge/run'), args=[])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='verify an existing installation offline')
    args = parser.parse_args()
    os.chdir(ROOT)
    os.umask(0o077)
    print(f'MUIO MCP: {platform.system()} {platform.machine()} | {ENV}', flush=True)
    for folder in (BASE, ENV, BIN, ENV / 'lib', ENV / 'pyvenv.cfg'):
        if folder.is_symlink() or (folder.exists() and getattr(folder.lstat(), 'st_file_attributes', 0)
                                   & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            sys.exit(f'Refusing a redirected path in {ENV}: {folder}')
    if ENV.exists() and not (ENV / 'pyvenv.cfg').is_file():
        sys.exit(f'Refusing to overwrite unrelated directory: {ENV}')
    if not shutil.which('uv'):
        sys.exit('Install uv before setting up the bridge.')
    if not WIN and not os.access(ROOT / 'bridge/run', os.X_OK):
        sys.exit('Missing executable bridge/run. Check permissions.')
    for item in ['DataStorage/' + k + '.json' for k in ('Parameters','Variables','Duals','Indicators')] + ['SOLVERs/model.v.5.7.txt']:
        if not (ROOT / 'WebAPP' / item).is_file():
            sys.exit(f'Restore WebAPP/{item} from the checkout.')
    for key in ('VIRTUAL_ENV','UV_PROJECT_ENVIRONMENT','UV_TARGET','UV_PREFIX','UV_SYSTEM_PYTHON','PYTHONHOME','PYTHONPATH'):
        os.environ.pop(key, None)
    paths = [str(BASE / 'bin'), os.environ.get('PATH', '')]
    if sys.platform == 'darwin':
        paths.extend(['/opt/homebrew/bin', '/usr/local/bin'])
    if sys.platform.startswith('linux'):
        os.environ['LD_LIBRARY_PATH'] = str(BASE/'lib') + ':' + (os.getenv('LD_LIBRARY_PATH') or '/usr/lib')
    os.environ['PATH'] = os.pathsep.join(paths)
    for tool, flag in [('glpsol', '--version'), ('cbc', '-stop')]:
        path = shutil.which(tool)
        if not path:
            sys.exit(f'Missing {tool} on PATH. See README.md for {platform.system()} solver installation.')
        subprocess.run([path, flag], check=True, timeout=15, stdout=subprocess.DEVNULL)
        print(f'{tool}: {path}', flush=True)
    if not ENV.exists():
        if args.check:
            sys.exit(f'Missing {ENV}. Run setup first.')
        subprocess.run(['uv','--no-config','venv','--python','3.11',str(ENV)], check=True)
    subprocess.run([str(PYTHON), '-IB', '-c', '''
from pathlib import Path
import sys
if sys.version_info[:2] != (3,11) or sys.prefix == sys.base_prefix or Path(sys.prefix).resolve() != Path(sys.argv[1]):
    sys.exit('Expected a dedicated Python 3.11 virtual environment.')
''', str(ENV)], check=True)
    if not args.check:
        subprocess.run(['uv','--no-config','pip','install','--python',str(PYTHON),'-r','bridge/requirements.txt'], check=True)
    subprocess.run(['uv','--offline','--no-config','pip','check','--python',str(PYTHON)], check=True)
    subprocess.run([str(PYTHON), '-IB', '-c', '''
from importlib.metadata import version
from pathlib import Path
for line in Path('bridge/requirements.txt').read_text().splitlines():
    if line.strip() and not line.startswith('#'):
        name, pinned = line.split('==')
        if version(name) != pinned:
            raise SystemExit('Expected ' + line + '. Rerun setup.')
'''], check=True)
    subprocess.run([str(PYTHON), '-X', 'utf8', '-B', 'bridge/generate_reference.py', '--probe'], check=True)
    print('MUIO stdio command:', launcher()['command'])
    print(json.dumps(launcher()))


if __name__ == '__main__':
    main()
