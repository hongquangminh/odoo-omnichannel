#!/usr/bin/env python3
"""Deterministic AST guardrail forbidding f-strings passed directly to ``cr.execute(...)``.

Uses only Python 3.9+ standard library.
Exit codes:
  0 = Clean
  1 = Violation detected
  2 = Usage error
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

EXCLUDED_DIRS = {".git", "__pycache__", "migrations", "i18n", "node_modules", ".venv", "venv"}
RULE_ID = "no-cr-execute-fstring"


def _is_excluded(rel_path: Path, *, explicit_file: bool = False) -> bool:
    parts = rel_path.parts
    if any(d in parts for d in EXCLUDED_DIRS):
        return True
    if "tests" in parts or "test" in parts:
        return True
    if rel_path.name.startswith("test_") or rel_path.name.endswith("_test.py"):
        return True
    if len(parts) >= 2 and parts[0] == ".github" and parts[1] == "scripts":
        if explicit_file and len(parts) >= 3 and parts[2] == "fixtures":
            return False
        return True
    return False


def scan_paths(repo: Path, targets: list[str] | None = None) -> list[tuple[str, int, str]]:
    """Return ``(rel_posix, lineno, message)`` for ``execute(f'...')`` calls."""
    repo = repo.resolve()
    py_files: list[tuple[Path, bool]] = []
    if targets:
        for raw in targets:
            p = Path(raw)
            candidate = p if p.is_absolute() else (repo / p)
            if candidate.is_dir():
                py_files.extend((path, False) for path in sorted(candidate.rglob("*.py")))
            elif candidate.is_file() and candidate.suffix == ".py":
                py_files.append((candidate, True))
    else:
        py_files = [(path, False) for path in sorted(repo.rglob("*.py"))]

    findings: list[tuple[str, int, str]] = []
    for py_file, explicit_file in py_files:
        try:
            rel = py_file.resolve().relative_to(repo)
        except ValueError:
            continue
        if _is_excluded(rel, explicit_file=explicit_file):
            continue
        try:
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel.as_posix())
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "execute"
                and node.args
                and isinstance(node.args[0], ast.JoinedStr)
            ):
                findings.append((
                    rel.as_posix(),
                    node.lineno,
                    "f-string passed to .execute()",
                ))
    return sorted(findings)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Disallow f-strings passed directly to cursor .execute()."
    )
    parser.add_argument("--repo", default=".", help="Repository root (default: .)")
    parser.add_argument("paths", nargs="*", help="Optional files or directories to scan")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    findings = scan_paths(repo, args.paths or None)
    if findings:
        for rel_posix, lineno, msg in findings:
            print(
                f"{rel_posix}:{lineno}: [{RULE_ID}] {msg}; "
                "use odoo.tools.SQL(..., SQL.identifier(...)) or literal SQL branches."
            )
        return 1

    print("OK: 0 f-string .execute() calls found.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
