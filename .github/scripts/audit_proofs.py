"""Select the release proofs and check their actual Odoo 20 execution."""
import argparse
import os
from pathlib import Path
import re


def select(docs, mode, modules=None):
    if mode == 'quick':
        docs = docs.partition('## Audit regressions')[2].split('\n## ')[0]
    tags = {f'/{module}:{cls}.{method}' for module, cls, method in
            re.findall(r'(omni_\w+)/[\w/.-]+\.py::(\w+)::(\w+)', docs)
            if not modules or module in modules}
    if not tags:
        raise ValueError('Empty audit selection')
    return tags


def check(log, expected):
    started, skipped = set(), set()
    for module, action, name in re.findall(
            r'odoo\.addons\.(omni_\w+)\.tests\.\w+: (Starting|skipped) ([\w.]+) ', log):
        (started if action == 'Starting' else skipped).add(f'/{module}:{name}')
    problems = sorted((expected - started) | (expected & skipped))
    results = re.findall(r'odoo\.tests\.result: (\d+) failed, (\d+) error\(s\) of (\d+) tests', log)
    if not results or any(int(a) or int(b) or not int(n) for a, b, n in results):
        problems.append('Missing, empty or failing Odoo result')
    return problems


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['quick', 'standard'])
    parser.add_argument('--modules')
    parser.add_argument('--log', type=Path)
    args = parser.parse_args()
    tags = select(Path('docs/GUARANTEES.md').read_text(), args.mode,
                  args.modules.split(',') if args.modules else None)
    if not args.log:
        print(','.join(sorted(tags)))
    else:
        problems = check(args.log.read_text(errors='replace'), tags)
        result = 'FAIL' if problems else 'PASS'
        line = f'Audit {args.mode} — {len(tags)} required methods — {result}'
        print(line)
        if summary := os.getenv('GITHUB_STEP_SUMMARY'):
            with Path(summary).open('a') as stream:
                print(line, file=stream)
        if problems:
            raise SystemExit('\n'.join(problems))
