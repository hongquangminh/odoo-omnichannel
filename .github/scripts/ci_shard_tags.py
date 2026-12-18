"""Build disjoint Odoo --test-tags values so two jobs cover every imported test file once."""
import argparse
import ast
import json
import re
import sys
from pathlib import Path

# Odoo 20 TagsSelector spec, one comma-separated term. Copied from the CI image
# odoo:20.0-20261102 (odoo/tests/tag_selector.py) so a bad path fails before Odoo starts.
TAG_RE = re.compile(
    r'^([+-]?)(\*|\w*)(/[\w/.-]+.py)?(?:/(\w+))?(?::(\w*))?(?:\.(\w*))?(?:\[(.*)\])?$'
)


def imported_test_files(root, module):
    """Return test_*.py files imported by ``module/tests/__init__.py``, in path order."""
    init = Path(root) / module / 'tests' / '__init__.py'
    if not init.is_file():
        return []
    imported = []
    for node in ast.walk(ast.parse(init.read_text())):
        if not isinstance(node, ast.ImportFrom) or node.level != 1:
            continue
        names = [node.module.split('.')[0]] if node.module else [alias.name for alias in node.names]
        for name in names:
            if name.startswith('test_') and name not in imported:
                imported.append(name)
    files = []
    for name in imported:
        path = init.parent / f'{name}.py'
        if path.is_file():
            files.append(path)
    return files


def pack_files(files):
    """Split files into two bins by size so each job gets about half the source."""
    ordered = sorted(files, key=lambda path: (-path.stat().st_size, path.as_posix()))
    bins = {0: [], 1: []}
    weight = {0: 0, 1: 0}
    for path in ordered:
        part = 0 if weight[0] <= weight[1] else 1
        bins[part].append(path)
        weight[part] += path.stat().st_size
    if files and (not bins[0] or not bins[1]):
        raise ValueError('not enough test files to split across two jobs')
    return bins


def odoo_file_tag(root, path):
    relative = Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    return f'/{relative}'


def shard_tags(root, modules, part):
    """Return the --test-tags string for ``part`` (0 excludes part 1, 1 lists its files)."""
    modules = [module for module in modules if module]
    files = []
    for module in modules:
        files.extend(imported_test_files(root, module))
    bins = pack_files(files)
    if part == 0:
        terms = [f'/{module}' for module in modules]
        terms.extend(f'-{odoo_file_tag(root, path)}' for path in sorted(bins[1], key=lambda item: item.as_posix()))
    elif part == 1:
        terms = [odoo_file_tag(root, path) for path in sorted(bins[1], key=lambda item: item.as_posix())]
    else:
        raise ValueError(f'part must be 0 or 1, got {part}')
    for term in terms:
        if not TAG_RE.match(term):
            raise ValueError(f'invalid Odoo test tag {term}')
    return ','.join(terms)


def annotate_matrix(matrix):
    """Add a stable artifact key. Order of include entries stays as check_odoo_log planned it."""
    annotated = {'include': []}
    for item in matrix['include']:
        copied = dict(item)
        copied['key'] = 'finance' if item.get('cross_module_gate') == 'true' else 'core'
        annotated['include'].append(copied)
    return annotated


def expand_matrix(matrix):
    expanded = {'include': []}
    for item in matrix['include']:
        for part in (0, 1):
            copied = dict(item)
            copied['part'] = str(part)
            expanded['include'].append(copied)
    return expanded


def main(argv):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='command', required=True)
    tags = sub.add_parser('tags')
    tags.add_argument('--root', required=True)
    tags.add_argument('--modules', required=True)
    tags.add_argument('--part', type=int, required=True)
    sub.add_parser('annotate')
    sub.add_parser('expand')
    args = parser.parse_args(argv)
    try:
        if args.command == 'tags':
            print(shard_tags(args.root, args.modules.split(','), args.part))
            return 0
        matrix = json.load(sys.stdin)
        result = annotate_matrix(matrix) if args.command == 'annotate' else expand_matrix(matrix)
        print(json.dumps(result, separators=(',', ':')))
        return 0
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as error:
        print(f'Check failed: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
