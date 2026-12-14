#!/usr/bin/env python3
"""Deterministic AST guardrail requiring an explanation comment on '.sudo()' calls.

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
import io
import json
import sys
import tokenize
from pathlib import Path
from typing import Any

EXCLUDED_DIRS = {".git", "__pycache__", "migrations", "i18n", "node_modules", ".venv", "venv"}
RULE_ID = "orm-sudo-unexplained"


def _is_excluded(rel_path: Path) -> bool:
    parts = rel_path.parts
    if any(d in parts for d in EXCLUDED_DIRS):
        return True
    if "tests" in parts or "test" in parts:
        return True
    if rel_path.name.startswith("test_") or rel_path.name.endswith("_test.py"):
        return True
    return len(parts) >= 2 and parts[0] == ".github" and parts[1] == "scripts"


def _is_sudo_false_call(node: ast.Call) -> bool:
    """Return True for '.sudo(False)' / '.sudo(flag=False)' privilege-drop calls."""
    if len(node.args) == 1 and not node.keywords:
        arg = node.args[0]
        return isinstance(arg, ast.Constant) and arg.value is False
    if not node.args and len(node.keywords) == 1 and node.keywords[0].arg == "flag":
        val = node.keywords[0].value
        return isinstance(val, ast.Constant) and val.value is False
    return False


def _extract_comments(source: str) -> tuple[dict[int, str], set[int]]:
    """Return (comments_by_line, standalone_comment_lines) using Python's tokenizer."""
    comments_by_line: dict[int, str] = {}
    standalone_lines: set[int] = set()
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type != tokenize.COMMENT:
                continue
            lineno = tok.start[0]
            comments_by_line[lineno] = tok.string
            if tok.line[: tok.start[1]].strip() == "":
                standalone_lines.add(lineno)
    except (tokenize.TokenError, IndentationError):
        pass
    return comments_by_line, standalone_lines


class _SudoVisitor(ast.NodeVisitor):
    def __init__(
        self,
        rel_posix: str,
        comment_lines: dict[int, str],
        standalone_comment_lines: set[int],
    ) -> None:
        self.rel_posix = rel_posix
        self.comment_lines = comment_lines
        self.standalone_comment_lines = standalone_comment_lines
        self.findings: list[tuple[str, int]] = []
        self._stmts: list[ast.stmt] = []
        self._funcs: list[ast.FunctionDef | ast.AsyncFunctionDef] = []

    def visit(self, node: ast.AST) -> Any:
        if not isinstance(node, ast.stmt):
            return super().visit(node)
        self._stmts.append(node)
        try:
            return super().visit(node)
        finally:
            self._stmts.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._funcs.append(node)
        try:
            self.generic_visit(node)
        finally:
            self._funcs.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._funcs.append(node)
        try:
            self.generic_visit(node)
        finally:
            self._funcs.pop()

    def _sudo_explained(self, call_line: int) -> bool:
        """True if '.sudo()' has a nearby real comment or 'sudo' in the function docstring/header."""
        if call_line in self.comment_lines or (call_line - 1) in self.standalone_comment_lines:
            return True
        if self._stmts:
            start = self._stmts[-1].lineno
            if any(ln in self.comment_lines for ln in range(start, call_line + 1)) or (
                (start - 1) in self.standalone_comment_lines
            ):
                return True
        if self._funcs:
            fn = self._funcs[-1]
            doc = ast.get_docstring(fn)
            if doc and "sudo" in doc.lower():
                return True
            if fn.body:
                head_end = fn.body[0].end_lineno or fn.body[0].lineno
                for ln in range(fn.lineno, min(head_end, call_line)):
                    if ln in self.comment_lines and "sudo" in self.comment_lines[ln].lower():
                        return True
        return False

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and node.func.attr == "sudo":
            if not _is_sudo_false_call(node) and not self._sudo_explained(node.lineno):
                self.findings.append((self.rel_posix, node.lineno))
        self.generic_visit(node)


def scan_paths(repo: Path, targets: list[str] | None = None) -> list[tuple[str, int]]:
    """Scan Python files under repo (or explicit target paths) for unexplained '.sudo()' calls."""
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

    findings: list[tuple[str, int]] = []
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
        comments, standalone = _extract_comments(source)
        visitor = _SudoVisitor(rel.as_posix(), comments, standalone)
        visitor.visit(tree)
        findings.extend(visitor.findings)
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check for '.sudo()' calls lacking an explanation comment."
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
        by_file: dict[str, list[int]] = collections.defaultdict(list)
        for rel_posix, lineno in findings:
            by_file[rel_posix].append(lineno)

        regressions: list[str] = []
        for rel_posix, lines in sorted(by_file.items()):
            allowed = counts.get(f"{rel_posix}::{RULE_ID}", 0)
            if len(lines) > allowed:
                lines_str = ", ".join(f"L{ln}:.sudo()" for ln in lines)
                regressions.append(
                    f"{rel_posix}: {len(lines)} unexplained '.sudo()' call(s) > baseline {allowed} ({lines_str}). "
                    "Add a concise reason comment explaining the privilege/company scope, "
                    "or drop '.sudo()' and use '.with_company(...)' / record rules."
                )
        if regressions:
            for msg in regressions:
                print(msg)
            return 1
        print(f"OK: {len(findings)} unexplained '.sudo()' call(s) within ratchet baseline.")
        return 0

    if findings:
        for rel_posix, lineno in findings:
            print(
                f"{rel_posix}:{lineno}: [{RULE_ID}] '.sudo()' without an explanation comment; "
                "add a concise reason comment explaining the privilege/company scope, "
                "or drop '.sudo()' and use '.with_company(...)' / record rules."
            )
        return 1

    print("OK: 0 unexplained '.sudo()' calls found.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
