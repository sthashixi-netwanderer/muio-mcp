"""Standalone verifier distributed with MUIO research packages. Python 3.11+."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import tempfile


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def checksums(root):
    result = {}
    for p in root.rglob('*'):
        if p.is_symlink():
            raise ValueError('Symbolic links are not allowed in packages')
        if p.is_file() and p != root/'study_manifest.json':
            result[p.relative_to(root).as_posix()] = digest(p)
    return result


def inspect(root, expected=None):
    path = root/'study_manifest.json'
    if path.is_symlink() or not path.is_file():
        raise ValueError('Missing study manifest')
    manifest = json.loads(path.read_text(encoding='utf-8'))
    actual, saved = checksums(root), manifest['files']
    errors = sorted(name for name in actual.keys() | saved.keys() if actual.get(name) != saved.get(name))
    if expected and expected != digest(path):
        errors.append(path.name)
    return manifest, errors


def replay(root, index, run):
    with tempfile.TemporaryDirectory() as tmp:
        lp, output = Path(tmp)/'study.lp', Path(tmp)/'solution.txt'
        data = root/'results'/str(index)/'data_processed.txt'
        generate = ['glpsol', '--check', '-m', root/'methodology/model.v.5.7.txt', '-d', data, '--wlp', lp]
        if run['solver'] == 'cbc':
            solve = ['cbc', lp, 'solve', '-printing', 'all', '-solu', output]
            pattern = r'^Optimal\s+- objective value\s+(\S+)'
        elif run['solver'] == 'glpk':
            solve = ['glpsol', '--lp', lp, '-o', output]
            pattern = r'Status:\s+(?:INTEGER )?OPTIMAL\s+Objective:.*?=\s*(\S+)'
        else:
            raise ValueError('Unknown solver')
        for cmd in (generate, solve):
            subprocess.run(cmd, cwd=tmp, stdin=subprocess.DEVNULL, check=True, timeout=3600)
        with output.open() as stream:
            header = ''.join(stream.readline() for _ in range(10))
        match = re.search(pattern, header)
        if not match or not math.isclose(float(match[1]), run['objective'], abs_tol=1e-6, rel_tol=1e-8):
            raise ValueError(f"Objective or solve status differs for {run['run']}")
        print(f"{run['run']}: reproduced objective {match[1]}")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--solve', action='store_true')
    parser.add_argument('--manifest-sha256')
    args = parser.parse_args()
    directory = Path(__file__).resolve().parent
    record, mismatches = inspect(directory, args.manifest_sha256)
    if mismatches:
        raise SystemExit(f'Mismatched package files: {mismatches}')
    print('Checked', len(record['files']), 'files')
    if args.solve:
        for i, result in enumerate(record['runs']):
            replay(directory, i, result)
