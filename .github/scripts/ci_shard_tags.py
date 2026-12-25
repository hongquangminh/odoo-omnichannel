"""Build disjoint Odoo --test-tags values so N jobs cover every imported test file once."""
import argparse
import ast
import json
import re
import sys
from pathlib import Path

# Odoo 20 TagsSelector grammar with a literal .py suffix for generated file paths. Based on
# odoo:20.0-20261102 (odoo/tests/tag_selector.py) so a bad path fails before Odoo starts.
TAG_RE = re.compile(
    r'^([+-]?)(\*|\w*)(/[\w/.-]+\.py)?(?:/(\w+))?(?::(\w*))?(?:\.(\w*))?(?:\[(.*)\])?$'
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


def load_weights(path):
    """Return ``{relative path: seconds}`` from the measured-duration file."""
    data = json.loads(Path(path).read_text())
    seconds = data.get('seconds', data)
    return {key: float(value) for key, value in seconds.items()}


def file_weight(root, path, weights):
    """Seconds from the weight table, else 1s when a table is in use, else file size."""
    if not weights:
        return float(path.stat().st_size)
    relative = Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    return float(weights.get(relative, 1.0))


def pack_files(files, parts=2, weights=None, root=None):
    """Put the heaviest remaining file into the lightest bin."""
    if parts < 2:
        raise ValueError('parts must be at least 2')
    ordered = sorted(
        files,
        key=lambda path: (-file_weight(root, path, weights), path.as_posix()),
    )
    bins = {index: [] for index in range(parts)}
    totals = {index: 0.0 for index in range(parts)}
    for path in ordered:
        part = min(totals, key=lambda index: (totals[index], index))
        bins[part].append(path)
        totals[part] += file_weight(root, path, weights)
    if files and any(not bins[index] for index in range(parts)):
        raise ValueError(f'not enough test files to split across {parts} jobs')
    return bins


def odoo_file_tag(root, path):
    relative = Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    return f'/{relative}'


def shard_tags(root, modules, part, parts=2, weights=None):
    """Return --test-tags for ``part``. Part 0 is the module tags minus every other part."""
    if part < 0 or part >= parts:
        raise ValueError(f'part must be in 0..{parts - 1}, got {part}')
    modules = [module for module in modules if module]
    files = []
    for module in modules:
        files.extend(imported_test_files(root, module))
    bins = pack_files(files, parts=parts, weights=weights, root=root)
    if part == 0:
        held = []
        for index in range(1, parts):
            held.extend(bins[index])
        terms = [f'/{module}' for module in modules]
        terms.extend(f'-{odoo_file_tag(root, path)}' for path in sorted(held, key=lambda item: item.as_posix()))
    else:
        terms = [odoo_file_tag(root, path) for path in sorted(bins[part], key=lambda item: item.as_posix())]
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


def expand_matrix(matrix, parts=2):
    if parts < 2:
        raise ValueError('parts must be at least 2')
    expanded = {'include': []}
    for item in matrix['include']:
        for part in range(parts):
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
    tags.add_argument('--parts', type=int, default=2)
    tags.add_argument('--weights', default='')
    sub.add_parser('annotate')
    expand = sub.add_parser('expand')
    expand.add_argument('--parts', type=int, default=2)
    args = parser.parse_args(argv)
    try:
        if args.command == 'tags':
            weights = load_weights(args.weights) if args.weights else None
            print(shard_tags(
                args.root, args.modules.split(','), args.part, parts=args.parts, weights=weights,
            ))
            return 0
        matrix = json.load(sys.stdin)
        if args.command == 'annotate':
            result = annotate_matrix(matrix)
        else:
            result = expand_matrix(matrix, parts=args.parts)
        print(json.dumps(result, separators=(',', ':')))
        return 0
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as error:
        print(f'Check failed: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
