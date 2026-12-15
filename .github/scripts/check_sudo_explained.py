#!/usr/bin/env python3
"""Deterministic AST guardrail requiring an explanation comment on '.sudo()' calls.

Uses only Python 3.9+ standard library.
Exit codes:
  0 = Clean (or within ratchet baseline)
  1 = Regression / violation detected
  2 = Usage or baseline error

Baseline ratchet (when ``--baseline`` is set) compares per-file unexplained
counts to ``.garden/baseline.json`` and fails only on a net increase for that
file (new unexplained calls above the stored allowance).
"""

from __future__ import annotations

import argparse
import ast
import collections
import io
import json
import re
import sys
import tokenize
from pathlib import Path
from typing import Any

EXCLUDED_DIRS = {".git", "__pycache__", "migrations", "i18n", "node_modules", ".venv", "venv"}
RULE_ID = "orm-sudo-unexplained"

# Tooling / linter markers are never a privilege-elevation reason.
_INERT_COMMENT = re.compile(
    r"^#\s*(noqa\b|type:\s*|pylint:|fmt:|pragma:|pyright:|ruff:)",
    re.IGNORECASE,
)

# Comment or docstring must show privilege / ACL / company-scope intent.
# Avoid matching bare business nouns like "billing", "accountant", or "internal".
_REASON_COMMENT = re.compile(
    r"\bsudo\b|privileg|elevat(?:e|ed|ing|ion)|bypass|\bacl\b|\bir\.access\b|"
    r"permission|access(?:\s+right)?s?|record\s+rules?|"
    r"cannot\s+(?:read|write|complete|unlink|create)|"
    r"(?:may|might)\s+(?:not\s+)?(?:lack|read|write|have\s+access)|"
    r"lack(?:s)?\s+(?:read\s+|write\s+)?(?:access|permission|privileg)|"
    r"no\s+(?:direct\s+)?(?:acl|access|permission)|not\s+readable|invisible\s+to|"
    r"cross[- ]company|\bwith_company\b|unauthenticated|"
    r"read[- ]only|write\s+access|read\s+access|insert[- ]only|append[- ]only|"
    r"system\s+parameter|scoped\s+to|company(?:\s+check|\s+was\s+checked|\s+scope)|"
    r"group\s+and\s+company|verifying\s+the\s+user|checking\s+the\s+user|"
    r"never\s+(?:elevate|return\s+an\s+elevated)|drop\s+elevation|"
    r"without\s+(?:elevating|granting)|requires?\s+elevation|"
    r"accounting(?:-|\s+)?only|only\s+the\s+creator|ownership|private\s+to|"
    r"technical\s+(?:write|field|path|writes)|protected\s+rows?",
    re.IGNORECASE,
)

_COMPOUND_STMTS = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.With,
    ast.AsyncWith,
    ast.Try,
)


def _is_excluded(rel_path: Path, *, explicit_file: bool = False) -> bool:
    parts = rel_path.parts
    if any(d in parts for d in EXCLUDED_DIRS):
        return True
    if "tests" in parts or "test" in parts:
        return True
    if rel_path.name.startswith("test_") or rel_path.name.endswith("_test.py"):
        return True
    # Keep checker scripts out of repo-wide scans. Explicit fixture file paths
    # remain scannable so replay can assert exit 1/0 on sudo_{fail,pass}.py.
    if len(parts) >= 2 and parts[0] == ".github" and parts[1] == "scripts":
        if (
            explicit_file
            and len(parts) >= 3
            and parts[2] == "fixtures"
        ):
            return False
        return True
    return False


def _is_sudo_false_call(node: ast.Call) -> bool:
    """Return True for '.sudo(False)' / '.sudo(flag=False)' privilege-drop calls."""
    if len(node.args) == 1 and not node.keywords:
        arg = node.args[0]
        return isinstance(arg, ast.Constant) and arg.value is False
    if not node.args and len(node.keywords) == 1 and node.keywords[0].arg == "flag":
        val = node.keywords[0].value
        return isinstance(val, ast.Constant) and val.value is False
    return False


def _is_reason_text(text: str) -> bool:
    """True when comment/docstring text states a privilege-elevation reason."""
    stripped = text.strip()
    if not stripped:
        return False
    if stripped.startswith("#") and _INERT_COMMENT.match(stripped):
        return False
    return _REASON_COMMENT.search(stripped) is not None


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


def _first_executable_stmt(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
) -> ast.stmt | None:
    """Return the first non-docstring statement in ``fn``, if any."""
    body = fn.body
    if not body:
        return None
    first = body[0]
    if (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    ):
        return body[1] if len(body) > 1 else None
    return first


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

    def _preceding_standalone_block(self, before_line: int) -> list[int]:
        """Collect consecutive standalone comment lines immediately above ``before_line``."""
        lines: list[int] = []
        ln = before_line - 1
        while ln in self.standalone_comment_lines:
            lines.append(ln)
            ln -= 1
        return lines

    def _sudo_calls_in_stmt(self, stmt: ast.stmt) -> list[ast.Call]:
        """Return all non-privilege-drop '.sudo()' calls directly inside ``stmt``."""
        calls: list[ast.Call] = []

        class _Collector(ast.NodeVisitor):
            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                return

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                return

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                return

            def visit_Call(self, node: ast.Call) -> None:
                if (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "sudo"
                    and not _is_sudo_false_call(node)
                ):
                    calls.append(node)
                self.generic_visit(node)

        _Collector().visit(stmt)
        return calls

    @staticmethod
    def _sudo_report_line(call: ast.Call) -> int:
        return (
            call.func.end_lineno or call.func.lineno
            if isinstance(call.func, ast.Attribute)
            else call.lineno
        )

    @staticmethod
    def _sudo_receiver_key(call: ast.Call) -> str:
        if isinstance(call.func, ast.Attribute):
            return ast.dump(call.func.value)
        return ast.dump(call.func)

    def _reason_comments_for_call(self, call: ast.Call) -> list[str]:
        """Comments bound to this '.sudo()' call (or shared only across identical receivers)."""
        report_line = self._sudo_report_line(call)
        call_start = call.lineno
        stmt = self._stmts[-1] if self._stmts else None
        stmt_calls = self._sudo_calls_in_stmt(stmt) if stmt is not None else [call]
        distinct_receivers = {self._sudo_receiver_key(c) for c in stmt_calls}
        same_line_receivers = {
            self._sudo_receiver_key(c)
            for c in stmt_calls
            if self._sudo_report_line(c) == report_line
        }

        candidate_lines: set[int] = set()
        # Inline comment on the '.sudo()' line itself, unless two distinct receivers share that line.
        if len(same_line_receivers) <= 1 and report_line in self.comment_lines:
            candidate_lines.add(report_line)
        # Standalone comment block immediately above this '.sudo()' line (unless shared with another receiver).
        if len(same_line_receivers) <= 1:
            for ln in self._preceding_standalone_block(report_line):
                candidate_lines.add(ln)
            if call_start != report_line and len(distinct_receivers) == 1:
                for ln in self._preceding_standalone_block(call_start):
                    candidate_lines.add(ln)
        # Statement-level comment block applies only when all '.sudo()' calls in the statement share one receiver.
        if stmt is not None and len(distinct_receivers) == 1:
            for ln in self._preceding_standalone_block(stmt.lineno):
                candidate_lines.add(ln)

        return [self.comment_lines[ln] for ln in sorted(candidate_lines) if ln in self.comment_lines]

    def _sudo_explained(self, call: ast.Call) -> bool:
        """True if this '.sudo()' has a bound privilege-reason comment (or simple first-stmt docstring)."""
        for text in self._reason_comments_for_call(call):
            if _is_reason_text(text):
                return True

        # Function docstring with a privilege reason covers only a simple (non-compound)
        # first executable statement with a single distinct '.sudo()' receiver.
        if self._funcs and self._stmts:
            fn = self._funcs[-1]
            doc = ast.get_docstring(fn)
            if doc and _is_reason_text(doc):
                first = _first_executable_stmt(fn)
                if (
                    first is not None
                    and not isinstance(first, _COMPOUND_STMTS)
                    and self._stmts[-1] is first
                ):
                    first_calls = self._sudo_calls_in_stmt(first)
                    if len({self._sudo_receiver_key(c) for c in first_calls}) == 1:
                        return True
        return False

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and node.func.attr == "sudo":
            report_line = self._sudo_report_line(node)
            if not _is_sudo_false_call(node) and not self._sudo_explained(node):
                self.findings.append((self.rel_posix, report_line))
        self.generic_visit(node)


def scan_paths(repo: Path, targets: list[str] | None = None) -> list[tuple[str, int]]:
    """Scan Python files under repo (or explicit target paths) for unexplained '.sudo()' calls."""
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

    findings: list[tuple[str, int]] = []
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
        comments, standalone = _extract_comments(source)
        visitor = _SudoVisitor(rel.as_posix(), comments, standalone)
        visitor.visit(tree)
        findings.extend(visitor.findings)
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Check for '.sudo()' calls lacking a privilege-reason explanation comment. "
            "With --baseline, fail only when a file's unexplained count exceeds its "
            "stored allowance (net-increase ratchet)."
        )
    )
    parser.add_argument("--repo", default=".", help="Repository root (default: .)")
    parser.add_argument(
        "--baseline",
        default=None,
        help=(
            "Optional ratchet baseline JSON (.garden/baseline.json); "
            "only per-file net increases above baseline fail."
        ),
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
