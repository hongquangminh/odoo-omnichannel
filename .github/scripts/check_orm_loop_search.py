#!/usr/bin/env python3
"""Deterministic AST guardrail for ORM search/read_group calls inside loops.

Uses only Python 3.9+ standard library.
Exit codes:
  0 = Clean (or within ratchet baseline)
  1 = Regression / violation detected
  2 = Usage or baseline error
"""

from __future__ import annotations

import argparse
import ast
import collections
import json
import sys
from pathlib import Path
from typing import Any

ORM_LOOP_METHODS = {"search", "search_count", "read_group", "_read_group"}
EXCLUDED_DIRS = {".git", "__pycache__", "migrations", "i18n", "node_modules", ".venv", "venv"}
RULE_ID = "orm-n-plus-one"


def _is_excluded(rel_path: Path) -> bool:
    parts = rel_path.parts
    if any(d in parts for d in EXCLUDED_DIRS):
        return True
    if "tests" in parts or "test" in parts:
        return True
    if rel_path.name.startswith("test_") or rel_path.name.endswith("_test.py"):
        return True
    return len(parts) >= 2 and parts[0] == ".github" and parts[1] == "scripts"


class _LoopOrmVisitor(ast.NodeVisitor):
    def __init__(self, rel_posix: str) -> None:
        self.rel_posix = rel_posix
        self.loop_depth = 0
        self.findings: list[tuple[str, int, str]] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        saved = self.loop_depth
        self.loop_depth = 0
        self.generic_visit(node)
        self.loop_depth = saved

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        saved = self.loop_depth
        self.loop_depth = 0
        self.generic_visit(node)
        self.loop_depth = saved

    def visit_Lambda(self, node: ast.Lambda) -> None:
        saved = self.loop_depth
        self.loop_depth = 0
        self.generic_visit(node)
        self.loop_depth = saved

    def visit_For(self, node: ast.For) -> None:
        self.visit(node.iter)
        self.visit(node.target)
        self.loop_depth += 1
        for stmt in node.body:
            self.visit(stmt)
        self.loop_depth -= 1
        for stmt in node.orelse:
            self.visit(stmt)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self.visit(node.iter)
        self.visit(node.target)
        self.loop_depth += 1
        for stmt in node.body:
            self.visit(stmt)
        self.loop_depth -= 1
        for stmt in node.orelse:
            self.visit(stmt)

    def visit_While(self, node: ast.While) -> None:
        self.loop_depth += 1
        self.visit(node.test)
        for stmt in node.body:
            self.visit(stmt)
        self.loop_depth -= 1
        for stmt in node.orelse:
            self.visit(stmt)

    def _visit_comprehension(self, generators: list[ast.comprehension], visit_elts: Any) -> None:
        if not generators:
            visit_elts()
            return
        self.visit(generators[0].iter)
        self.loop_depth += 1
        try:
            for idx, gen in enumerate(generators):
                if idx > 0:
                    self.visit(gen.iter)
                self.visit(gen.target)
                for if_expr in gen.ifs:
                    self.visit(if_expr)
            visit_elts()
        finally:
            self.loop_depth -= 1

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension(node.generators, lambda: self.visit(node.elt))

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension(node.generators, lambda: self.visit(node.elt))

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension(node.generators, lambda: self.visit(node.elt))

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comprehension(node.generators, lambda: (self.visit(node.key), self.visit(node.value)))

    def visit_Call(self, node: ast.Call) -> None:
        if self.loop_depth > 0 and isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            if attr in ORM_LOOP_METHODS:
                is_regex = (
                    attr == "search"
                    and isinstance(node.func.value, ast.Name)
                    and (node.func.value.id == "re" or node.func.value.id.isupper())
                )
                if not is_regex:
                    self.findings.append((self.rel_posix, node.lineno, attr))
        self.generic_visit(node)


def scan_paths(repo: Path, targets: list[str] | None = None) -> list[tuple[str, int, str]]:
    """Scan Python files under repo (or explicit target paths) for loop ORM queries."""
    repo = repo.resolve()
    py_files: list[Path] = []
    if targets:
        for raw in targets:
            p = Path(raw)
            candidate = p if p.is_absolute() else (repo / p)
            if candidate.is_dir():
                py_files.extend(sorted(candidate.rglob("*.py")))
            elif candidate.is_file() and candidate.suffix == ".py":
                py_files.append(candidate)
    else:
        py_files = sorted(repo.rglob("*.py"))

    findings: list[tuple[str, int, str]] = []
    for py_file in py_files:
        try:
            rel = py_file.resolve().relative_to(repo)
        except ValueError:
            continue
        if _is_excluded(rel):
            continue
        try:
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel.as_posix())
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        visitor = _LoopOrmVisitor(rel.as_posix())
        visitor.visit(tree)
        findings.extend(visitor.findings)
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check for ORM search/search_count/read_group calls inside loops."
    )
    parser.add_argument("--repo", default=".", help="Repository root (default: .)")
    parser.add_argument(
        "--baseline",
        default=None,
        help="Optional ratchet baseline JSON (.garden/baseline.json); only regressions above baseline fail.",
    )
    parser.add_argument("paths", nargs="*", help="Optional files or directories to scan")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    findings = scan_paths(repo, args.paths or None)

    if args.baseline:
        baseline_path = Path(args.baseline)
        if not baseline_path.is_absolute():
            baseline_path = repo / baseline_path
        try:
            data = json.loads(baseline_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"Baseline error: {exc}", file=sys.stderr)
            return 2

        counts: dict[str, int] = data.get("counts") or {}
        by_file: dict[str, list[tuple[int, str]]] = collections.defaultdict(list)
        for rel_posix, lineno, attr in findings:
            by_file[rel_posix].append((lineno, attr))

        regressions: list[str] = []
        for rel_posix, items in sorted(by_file.items()):
            allowed = counts.get(f"{rel_posix}::{RULE_ID}", 0)
            if len(items) > allowed:
                lines_str = ", ".join(f"L{ln}:.{attr}()" for ln, attr in items)
                regressions.append(
                    f"{rel_posix}: {len(items)} loop ORM query call(s) > baseline {allowed} ({lines_str}). "
                    "Collect IDs before the loop and batch via search([('id', 'in', ids)]) or search_read()."
                )
        if regressions:
            for msg in regressions:
                print(msg)
            return 1
        print(f"OK: {len(findings)} loop ORM query call(s) within ratchet baseline.")
        return 0

    if findings:
        for rel_posix, lineno, attr in findings:
            print(
                f"{rel_posix}:{lineno}: [{RULE_ID}] '.{attr}()' inside loop; "
                "collect IDs before the loop and batch via search([('id', 'in', ids)]) or search_read()."
            )
        return 1

    print("OK: 0 loop ORM query calls found.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
