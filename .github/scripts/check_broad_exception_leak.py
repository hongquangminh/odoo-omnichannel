#!/usr/bin/env python3
"""Deterministic AST guardrail forbidding raw exception leaks in broad/requests except blocks.

Catches raw ``ex`` / ``str(ex)`` uses inside ``except`` handlers that catch
``Exception``, ``BaseException``, bare ``except:``, or ``requests.*`` exceptions,
unless guarded by ``isinstance(ex, <safe allowlist>)`` or formatted with
``format_safe_error(ex)`` / ``type(ex).__name__``.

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
RULE_ID = "sec-broad-exception-leak"

SAFE_EXCEPTION_TYPES = frozenset({
    "UserError",
    "ValidationError",
    "ShopeeAPIError",
    "ShopeeResponseFormatError",
    "ShopeeAuthError",
    "ShopeeHTTPError",
})

SINK_CALL_NAMES = frozenset({
    "debug",
    "info",
    "warning",
    "error",
    "exception",
    "critical",
    "UserError",
    "ValidationError",
    "RetryableJobError",
    "ShopeeHTTPError",
    "_omni_alert",
    "write",
    "activity_schedule",
    "message_post",
    "create",
})

REMEDIATION = (
    "use format_safe_error(ex) or type(ex).__name__, or guard str(ex) with "
    "isinstance(ex, (UserError, ValidationError, ShopeeAPIError, ShopeeResponseFormatError))."
)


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


def _dotted_tail(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _catches_broad_or_requests(exc_type: ast.AST | None) -> bool:
    if exc_type is None:
        return True
    candidates = exc_type.elts if isinstance(exc_type, ast.Tuple) else [exc_type]
    for item in candidates:
        name = _dotted_tail(item)
        if name in {"Exception", "BaseException", "RequestException"}:
            return True
        if isinstance(item, ast.Attribute):
            root = ast.unparse(item)
            if root == "requests" or root.startswith("requests."):
                return True
    return False


def _is_safe_isinstance_test(test: ast.AST, ex_name: str) -> bool:
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        return any(_is_safe_isinstance_test(val, ex_name) for val in test.values)
    if (
        isinstance(test, ast.Call)
        and isinstance(test.func, ast.Name)
        and test.func.id == "isinstance"
        and len(test.args) == 2
        and isinstance(test.args[0], ast.Name)
        and test.args[0].id == ex_name
    ):
        type_arg = test.args[1]
        elts = type_arg.elts if isinstance(type_arg, ast.Tuple) else [type_arg]
        return bool(elts) and all(_dotted_tail(elt) in SAFE_EXCEPTION_TYPES for elt in elts)
    return False


def _is_raw_ex_name(node: ast.AST, ex_name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == ex_name


def _call_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


class _BroadExceptionLeakVisitor(ast.NodeVisitor):
    """Walk one broad/requests ExceptHandler body while tracking safe isinstance guards."""

    def __init__(self, rel_posix: str, ex_name: str) -> None:
        self.rel_posix = rel_posix
        self.ex_name = ex_name
        self._guard_depth = 0
        self.findings: list[tuple[str, int, str]] = []
        self._seen: set[tuple[int, str]] = set()

    def _record(self, lineno: int, msg: str) -> None:
        if self._guard_depth > 0:
            return
        key = (lineno, msg)
        if key not in self._seen:
            self._seen.add(key)
            self.findings.append((self.rel_posix, lineno, msg))

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        # Stop at nested handlers that shadow the same exception variable name.
        if node.name == self.ex_name:
            return
        self.generic_visit(node)

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        safe = _is_safe_isinstance_test(node.test, self.ex_name)
        if safe:
            self._guard_depth += 1
        for stmt in node.body:
            self.visit(stmt)
        if safe:
            self._guard_depth -= 1
        for stmt in node.orelse:
            self.visit(stmt)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self.visit(node.test)
        safe = _is_safe_isinstance_test(node.test, self.ex_name)
        if safe:
            self._guard_depth += 1
        self.visit(node.body)
        if safe:
            self._guard_depth -= 1
        self.visit(node.orelse)

    def visit_FormattedValue(self, node: ast.FormattedValue) -> None:
        if _is_raw_ex_name(node.value, self.ex_name):
            self._record(node.lineno, f"raw exception '{self.ex_name}' interpolated in f-string")
            return
        self.generic_visit(node)

    def _contains_raw_ex_in_format_rhs(self, node: ast.AST) -> bool:
        if _is_raw_ex_name(node, self.ex_name):
            return True
        if isinstance(node, (ast.Tuple, ast.List)):
            return any(_is_raw_ex_name(elt, self.ex_name) for elt in node.elts)
        if isinstance(node, ast.Dict):
            return any(_is_raw_ex_name(val, self.ex_name) for val in node.values if val is not None)
        return False

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if isinstance(node.op, ast.Mod) and self._contains_raw_ex_in_format_rhs(node.right):
            self._record(node.lineno, f"raw exception '{self.ex_name}' formatted with '%'")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if _is_raw_ex_name(node.value, self.ex_name) and node.attr == "args":
            self._record(node.lineno, f"raw '{self.ex_name}.args' in broad/requests except block")
            return
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = _call_name(node)
        if (
            isinstance(node.func, ast.Name)
            and name in {"str", "repr"}
            and len(node.args) == 1
            and _is_raw_ex_name(node.args[0], self.ex_name)
        ):
            self._record(node.lineno, f"raw '{name}({self.ex_name})' in broad/requests except block")
            return
        if isinstance(node.func, ast.Attribute) and name == "format":
            if any(_is_raw_ex_name(arg, self.ex_name) for arg in node.args) or any(
                _is_raw_ex_name(kw.value, self.ex_name) for kw in node.keywords
            ):
                self._record(node.lineno, f"raw exception '{self.ex_name}' passed to '.format()'")
        if name in SINK_CALL_NAMES:
            for arg in node.args:
                if _is_raw_ex_name(arg, self.ex_name):
                    self._record(node.lineno, f"raw exception '{self.ex_name}' passed to '{name}()'")
            for kw in node.keywords:
                if kw.arg == "exc_info":
                    continue
                if _is_raw_ex_name(kw.value, self.ex_name):
                    self._record(node.lineno, f"raw exception '{self.ex_name}' passed to '{name}({kw.arg}=...)'")
        self.generic_visit(node)


def scan_paths(repo: Path, targets: list[str] | None = None) -> list[tuple[str, int, str]]:
    """Return ``(rel_posix, lineno, message)`` for raw exception leaks."""
    repo = repo.resolve()
    py_files: list[tuple[Path, bool]] = []
    if targets:
        for raw in targets:
            path = Path(raw)
            candidate = path if path.is_absolute() else (repo / path)
            if candidate.is_dir():
                py_files.extend((item, False) for item in sorted(candidate.rglob("*.py")))
            elif candidate.is_file() and candidate.suffix == ".py":
                py_files.append((candidate, True))
    else:
        py_files = [(item, False) for item in sorted(repo.rglob("*.py"))]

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
            if not isinstance(node, ast.ExceptHandler) or not node.name:
                continue
            if not _catches_broad_or_requests(node.type):
                continue
            visitor = _BroadExceptionLeakVisitor(rel.as_posix(), node.name)
            for stmt in node.body:
                visitor.visit(stmt)
            findings.extend(visitor.findings)
    return sorted(findings)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Disallow raw exception leaks in broad or requests.* except handlers."
    )
    parser.add_argument("--repo", default=".", help="Repository root (default: .)")
    parser.add_argument("paths", nargs="*", help="Optional files or directories to scan")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"Error: repository directory not found: {repo}", file=sys.stderr)
        return 2
    findings = scan_paths(repo, args.paths or None)
    if findings:
        for rel_posix, lineno, msg in findings:
            print(f"{rel_posix}:{lineno}: [{RULE_ID}] {msg}; {REMEDIATION}")
        return 1

    print("OK: 0 raw exception leaks found in broad/requests except blocks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
