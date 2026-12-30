#!/usr/bin/env python3
"""Single public build entry for the primary site and the mounted mirror."""
import os
from pathlib import Path
import re
import subprocess
import time

ROOT = Path(__file__).resolve().parents[1]
STEPS = (
    'npm run sync',
    'python3 tools/patch-theme.py',
    'python3 tools/copy-vendor.py',
    'hexo generate',
    'node tools/build-search-index.js',
    'python3 tools/verify-site.py',
)


def run(command):
    start = time.monotonic()
    print(f'▶ {command}', flush=True)
    errors = []
    with subprocess.Popen(command.split(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, errors='replace', cwd=ROOT) as process:
        for line in process.stdout:
            clean = re.sub(r'\x1b\[[0-9;]*m', '', line)
            if re.match(r'^\s*(ERROR|FATAL)\b', clean):
                errors.append(clean.strip())
            if not clean.startswith('INFO  Generated: '):
                print(line, end='')
    print(f'{command}: {time.monotonic()-start:.1f}s', flush=True)
    if process.returncode or errors:
        raise SystemExit(f'{command}: exit={process.returncode}; errors={errors[:5]}')


if __name__ == '__main__':
    os.environ['TZ'] = 'UTC'
    os.environ['PATH'] = str(ROOT/'node_modules/.bin') + os.pathsep + os.environ['PATH']
    for step in STEPS:
        run(step)
