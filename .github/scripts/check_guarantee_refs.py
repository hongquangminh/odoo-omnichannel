"""Fail CI when a file::Class::method proof in GUARANTEES.md no longer exists."""
import ast
from functools import cache
from pathlib import Path
import re


@cache
def methods(filename):
    path = Path(filename)
    if not path.is_file():
        return set()
    return {
        (cls.name, node.name)
        for cls in ast.parse(path.read_text()).body if isinstance(cls, ast.ClassDef)
        for node in cls.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


references = re.findall(r'([\w/.-]+\.py)::(\w+)::(\w+)', Path('docs/GUARANTEES.md').read_text())
if not references:
    raise SystemExit('No test references found in docs/GUARANTEES.md')
missing = [
    f'{filename}::{class_name}::{method}'
    for filename, class_name, method in references
    if (class_name, method) not in methods(filename)
]
if missing:
    raise SystemExit('Missing test references:\n' + '\n'.join(missing))
print(f'Checked {len(references)} test references in docs/GUARANTEES.md')
