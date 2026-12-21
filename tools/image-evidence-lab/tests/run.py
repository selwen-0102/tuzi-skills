#!/usr/bin/env python3
"""Run isolated mock regressions; no external inference or repository test output."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    node = shutil.which('node')
    if node is None:
        print('Node.js is required for the frontend mock tests.', file=sys.stderr)
        return 1
    env = os.environ.copy()
    env['PYTHON'] = sys.executable
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    # Dependencies and the server are imported by child interpreters only.
    scripts = [
        'tests/api-playground/test_generation_api.py',
        'tests/api-playground/test_generation_server.py',
        'tests/api-playground/test_request_format_data.py',
    ]
    commands = [[sys.executable, '-B', path] for path in scripts]
    commands.append([node, '--check', 'app/generation_ui.js'])
    commands.extend([node, f'tests/{name}.cjs'] for name in [
        'test_generation_simple',
        'test_generation_parameters',
        'test_generation_union',
        'test_generation_real_profiles',
        'test_generation_recovery',
        'test_generation_parameter_preservation',
        'test_generation_flexible_formats',
        'test_generation_flexible_formats_independent',
        'test_generation_storage',
    ])
    for command in commands:
        print(f"Running: {' '.join(command[1:])}", flush=True)
        result = subprocess.run(command, cwd=ROOT, env=env, check=False)
        if result.returncode:
            return result.returncode
    print('PASS: API, HTTP, parameter data, JavaScript syntax and 9 UI mock suites.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
