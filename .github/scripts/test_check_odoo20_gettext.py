#!/usr/bin/env python3
"""Fixture tests for check_odoo20_gettext.py."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "check_odoo20_gettext.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
REPO = Path(__file__).resolve().parents[2]


def run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(REPO), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def main() -> int:
    fail_res = run([str(FIXTURES / "gettext_fail.py")])
    assert fail_res.returncode == 1, f"Expected exit 1 on fail fixture, got {fail_res.returncode}: {fail_res.stdout}"
    assert "no-legacy-odoo-gettext" in fail_res.stdout, f"Missing rule ID in output: {fail_res.stdout}"

    pass_res = run([str(FIXTURES / "gettext_pass.py")])
    assert pass_res.returncode == 0, f"Expected exit 0 on pass fixture, got {pass_res.returncode}: {pass_res.stdout}"

    repo_res = run([])
    assert repo_res.returncode == 0, f"Expected exit 0 on repo scan, got {repo_res.returncode}: {repo_res.stdout}"

    print("OK: test_check_odoo20_gettext passed (fail=1, pass=0, repo=0).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
