#!/usr/bin/env python3
"""Fixture tests for check_broad_exception_leak.py."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "check_broad_exception_leak.py"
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
    fail_res = run([str(FIXTURES / "broad_exc_leak_fail.py")])
    assert fail_res.returncode == 1, f"Expected exit 1 on fail fixture, got {fail_res.returncode}: {fail_res.stdout}"
    lines = [line for line in fail_res.stdout.splitlines() if "sec-broad-exception-leak" in line]
    assert len(lines) == 10, f"Expected 10 violations in fail fixture, got {len(lines)}:\n{fail_res.stdout}"
    assert "warning()" in fail_res.stdout, f"Missing logger violation:\n{fail_res.stdout}"
    assert "str(ex)" in fail_res.stdout, f"Missing str(ex) violation:\n{fail_res.stdout}"
    assert "repr(ex)" in fail_res.stdout, f"Missing repr(ex) violation:\n{fail_res.stdout}"
    assert "'.format()'" in fail_res.stdout, f"Missing .format() violation:\n{fail_res.stdout}"
    assert "formatted with '%'" in fail_res.stdout, f"Missing % formatting violation:\n{fail_res.stdout}"
    assert "ex.args" in fail_res.stdout, f"Missing ex.args violation:\n{fail_res.stdout}"
    assert "message_post(body=...)" in fail_res.stdout, f"Missing message_post violation:\n{fail_res.stdout}"

    pass_res = run([str(FIXTURES / "broad_exc_leak_pass.py")])
    assert pass_res.returncode == 0, f"Expected exit 0 on pass fixture, got {pass_res.returncode}: {pass_res.stdout}"

    repo_res = run([])
    assert repo_res.returncode == 0, f"Expected exit 0 on repo scan, got {repo_res.returncode}: {repo_res.stdout}"

    print("OK: test_check_broad_exception_leak passed (fail=1/10 hits, pass=0, repo=0).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
