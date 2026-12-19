"""Pytest configuration and shared fixtures for the Cr100-Bridge E2E test suite."""
from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO_ROOT / 'tools'
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def pytest_configure(config):
    config.addinivalue_line('markers', 'emulator: requires real CR100 and/or ZP80 SH4 QEMU emulators and isolated TAP bridges')
    config.addinivalue_line('markers', 'fullstack: full-stack live-process E2E tests (no QEMU required)')
    config.addinivalue_line('markers', 'browser: Playwright Chromium E2E tests driving the real Web UI')
    config.addinivalue_line('markers', 'airplay: real shairport-sync / nqptp / ffmpeg AirPlay 2 E2E tests')


@pytest.fixture(scope='session')
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture(scope='session')
def tools_dir() -> Path:
    return TOOLS_DIR


@pytest.fixture
def live_radio_show():
    """Choose an on-air show from the raw provider feed before testing the catalog."""
    import radiotime
    client = radiotime.RadioTimeClient()
    candidates = {'p17': 'Fresh Air'}
    for station in client.search('npr', 'stations').body:
        if station.get('show_id') and station.get('current_track'):
            candidates.setdefault(station['show_id'], station['current_track'])
    for guide, title in list(candidates.items())[:15]:
        rows = client.request('Tune.ashx', dict(c='pbrowse', id=guide)).body
        if [row.get('key') for row in rows[:2]] == ['liveShow', 'topics']:
            return {'id': 'show:' + guide, 'kind': 'show', 'title': title}
    pytest.fail('No currently airing show with recent episodes found in the RadioTime feed')
