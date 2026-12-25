#!/usr/bin/env python3
"""Tests for check_manifest.py (Community-only depends and omni_core boundary)."""

import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / 'check_manifest.py'
REPO = Path(__file__).resolve().parents[2]


def run(paths):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, paths)],
        capture_output=True,
        text=True,
        check=False,
    )


def main():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)

        good_dir = tmp / 'omni_core'
        good_dir.mkdir()
        good_manifest = good_dir / '__manifest__.py'
        good_manifest.write_text("{'name': 'Omni Core', 'depends': ['sale_stock', 'account']}\n", encoding='utf-8')
        res = run([good_manifest])
        assert res.returncode == 0, f'Expected pass for good manifest, got {res.returncode}: {res.stderr}'

        ee_dir = tmp / 'omni_demo'
        ee_dir.mkdir()
        ee_manifest = ee_dir / '__manifest__.py'
        ee_manifest.write_text("{'name': 'Demo', 'depends': ['base', 'sale_shopee']}\n", encoding='utf-8')
        res = run([ee_manifest])
        assert res.returncode == 1, f'Expected fail for EE depends, got {res.returncode}: {res.stderr}'
        assert 'compat-ee-depends' in res.stderr, f'Missing compat-ee-depends: {res.stderr}'

        for dependency in ('sale_tiktok', 'sale_lazada', None, '', 42):
            ee_manifest.write_text(repr({'name': 'Demo', 'depends': [dependency]}), encoding='utf-8')
            res = run([ee_manifest])
            assert res.returncode == 1, f'Unexpected result for {dependency!r}: {res.stderr}'

        bad_core_dir = tmp / 'bad' / 'omni_core'
        bad_core_dir.mkdir(parents=True)
        bad_core_manifest = bad_core_dir / '__manifest__.py'
        bad_core_manifest.write_text("{'name': 'Omni Core', 'depends': ['omni_shopee']}\n", encoding='utf-8')
        res = run([bad_core_manifest])
        assert res.returncode == 1, f'Expected fail for omni_core connector dep, got {res.returncode}: {res.stderr}'
        assert 'arch-core-no-connector-depends' in res.stderr, (
            f'Missing arch-core-no-connector-depends: {res.stderr}'
        )

    manifests = sorted(REPO.glob('*/__manifest__.py'))
    assert manifests, 'Expected addon manifests in repository'
    res = run(manifests)
    assert res.returncode == 0, f'Repo manifests failed: {res.stderr}'
    print(f'OK: test_check_manifest passed (fixture cases + {len(manifests)} repo manifests).')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
