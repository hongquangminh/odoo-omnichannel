"""Fail CI when a file::Class::method proof in GUARANTEES.md no longer exists."""
import ast
from pathlib import Path
import re

references = re.findall(r'([\w/.-]+\.py)::(\w+)::(\w+)', Path('docs/GUARANTEES.md').read_text())
assert references, 'No test references found in docs/GUARANTEES.md'
missing = []
for filename, class_name, method in references:
    path = Path(filename)
    classes = ast.parse(path.read_text()).body if path.is_file() else []
    if not any(
        isinstance(cls, ast.ClassDef) and cls.name == class_name
        and any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == method for node in cls.body)
        for cls in classes
    ):
        missing.append(f'{filename}::{class_name}::{method}')
assert not missing, 'Missing test references:\n' + '\n'.join(missing)
print(f'Checked {len(references)} test references in docs/GUARANTEES.md')
