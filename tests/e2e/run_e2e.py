#!/usr/bin/env python3
"""Unified end-to-end test & coverage runner for Cr100-Bridge.

Usage:
    .venv/bin/python tests/e2e/run_e2e.py [--mode fullstack|emulator|all|everything] [--coverage] [--report-json PATH]

Modes:
    fullstack   Fast full-stack live-process + Playwright browser + AirPlay 2 E2E tests (no QEMU).
    emulator    Real SH4 CR100 (R29 + Stock 4.3) + Latest ZP80 (S1 57.23) isolated-TAP E2E tests.
    all         Both fullstack and emulator E2E suites.
    everything  Existing 123 unit modules + fullstack E2E + emulator E2E, with unified coverage report.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO_ROOT / 'tools'
E2E_DIR = REPO_ROOT / 'tests' / 'e2e'


def _run_unit_with_coverage(cov_dir: Path, workers: int) -> int:
    runner = cov_dir / '_run_unit_mod.py'
    runner.write_text(
        'import socketserver, sys, unittest\n'
        'orig = socketserver.BaseServer.serve_forever\n'
        'socketserver.BaseServer.serve_forever = lambda self, poll_interval=0.01: orig(self, poll_interval)\n'
        'sys.path.insert(0, ".")\n'
        'unittest.main(module=None, argv=["unittest", sys.argv[1]])\n'
    )
    mods = [p.stem for p in sorted(TOOLS_DIR.glob('test_*.py'))]
    mods += ['cr100_flash.tests.' + p.stem for p in sorted((TOOLS_DIR / 'cr100_flash' / 'tests').glob('test_*.py'))]

    def run_one(mod: str) -> tuple[str, int, str]:
        env = dict(os.environ, COVERAGE_FILE=str(cov_dir / f'.coverage.unit.{mod}'))
        r = subprocess.run(
            [sys.executable, '-m', 'coverage', 'run', '--source', str(TOOLS_DIR),
             '--omit', '*/test_*.py,*/tests/*,*/__pycache__/*', str(runner), mod],
            cwd=TOOLS_DIR, env=env, capture_output=True, text=True, timeout=240,
        )
        return mod, r.returncode, r.stdout + r.stderr

    failed = []
    with concurrent.futures.ThreadPoolExecutor(max(1, workers)) as pool:
        for mod, rc, out in pool.map(run_one, mods):
            if rc not in (0, 5):
                failed.append((mod, rc, out))
    for mod, rc, out in failed:
        print(f'=== UNIT FAILED {mod} (exit {rc}) ===\n{out[-2000:]}', flush=True)
    print(f'Unit suite: {len(mods) - len(failed)}/{len(mods)} modules passed.', flush=True)
    return 1 if failed else 0


def _run_pytest(marker: str | None, cov_dir: Path | None, extra: list[str]) -> int:
    env = dict(os.environ)
    pytest_args = ['-m', marker] if marker else []
    pytest_args += [str(E2E_DIR), '-v', '--tb=short', *extra]
    if cov_dir is not None:
        env['CR100_E2E_COV_DIR'] = str(cov_dir)
        env['COVERAGE_FILE'] = str(cov_dir / f'.coverage.pytest.{marker or "all"}')
        cmd = [
            sys.executable, '-m', 'coverage', 'run',
            '--source', str(TOOLS_DIR),
            '--omit', '*/test_*.py,*/tests/*,*/__pycache__/*',
            '-m', 'pytest',
            *pytest_args,
        ]
    else:
        cmd = [sys.executable, '-m', 'pytest', *pytest_args]
    res = subprocess.run(cmd, cwd=REPO_ROOT, env=env)
    return res.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--mode', choices=['fullstack', 'emulator', 'all', 'everything'], default='all')
    parser.add_argument('--coverage', action='store_true', help='Collect combined line coverage across main & child bridge processes')
    parser.add_argument('--report-json', type=Path, help='Optional path to write JSON coverage summary')
    parser.add_argument('--workers', type=int, default=min(12, os.cpu_count() or 4))
    parser.add_argument('pytest_args', nargs=argparse.REMAINDER)
    args = parser.parse_args()

    extra = [a for a in args.pytest_args if a != '--']
    cov_dir = Path(tempfile.mkdtemp(prefix='cr100-e2e-cov-')) if args.coverage else None
    started = time.monotonic()
    rc = 0
    try:
        if args.mode == 'everything':
            if cov_dir is not None:
                rc |= _run_unit_with_coverage(cov_dir, args.workers)
            else:
                r = subprocess.run([sys.executable, str(TOOLS_DIR / 'run_tests.py'), '--workers', str(args.workers)], cwd=REPO_ROOT)
                rc |= r.returncode
            rc |= _run_pytest('fullstack', cov_dir, extra)
            rc |= _run_pytest('emulator', cov_dir, extra)
        elif args.mode == 'all':
            rc |= _run_pytest('fullstack', cov_dir, extra)
            rc |= _run_pytest('emulator', cov_dir, extra)
        else:
            rc |= _run_pytest(args.mode, cov_dir, extra)

        if cov_dir is not None:
            # Make root-owned coverage files from sudo zoneplayers readable for combining.
            subprocess.run(['sudo', '-n', 'chmod', '-R', 'a+rX', str(cov_dir)], check=False, stderr=subprocess.DEVNULL)
            cov_files = sorted(str(p) for p in cov_dir.glob('.coverage.*') if p.is_file())
            if cov_files:
                combined = cov_dir / '.coverage'
                subprocess.run([sys.executable, '-m', 'coverage', 'combine', '--data-file', str(combined), *cov_files], check=True)
                rep = subprocess.run(
                    [sys.executable, '-m', 'coverage', 'report', '--data-file', str(combined), '--sort=cover'],
                    cwd=REPO_ROOT,
                    capture_output=True,
                    text=True,
                )
                print('\n================ COMBINED COVERAGE REPORT ================')
                print(rep.stdout)
                if args.report_json:
                    args.report_json.parent.mkdir(parents=True, exist_ok=True)
                    subprocess.run(
                        [sys.executable, '-m', 'coverage', 'json', '--data-file', str(combined), '-o', str(args.report_json)],
                        cwd=REPO_ROOT,
                        check=True,
                    )
                    print(f'Wrote coverage JSON to {args.report_json}')
    finally:
        if cov_dir is not None:
            subprocess.run(['sudo', '-n', 'rm', '-rf', str(cov_dir)], check=False, stderr=subprocess.DEVNULL)
            shutil.rmtree(cov_dir, ignore_errors=True)

    print(f'Finished mode={args.mode} in {time.monotonic() - started:.1f}s (exit {rc})')
    return 1 if rc else 0


if __name__ == '__main__':
    sys.exit(main())
