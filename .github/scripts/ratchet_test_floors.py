"""Raise existing test floors using counts from every required CI context."""
import json
from pathlib import Path
import sys

from check_odoo_log import read_minimums


def ratchet(floors_path, counts_dir):
    floors = read_minimums(floors_path)
    names = ('standalone', 'shopee', 'cross-0', 'cross-1')
    groups = {name: read_minimums(counts_dir / f'{name}.json') for name in names}
    if set(groups['standalone']) != {'omni_core'} or set(groups['shopee']) != {'omni_shopee'}:
        raise ValueError('unexpected modules in dedicated test counts')
    cross_a, cross_b = groups['cross-0'], groups['cross-1']
    cross = cross_a | cross_b
    if (cross_a.keys() & cross_b.keys() or
            'omni_shopee' in cross or cross.keys() | {'omni_shopee'} != floors.keys()):
        raise ValueError('cross-module counts do not cover all configured test contexts')
    observed = cross | groups['shopee']
    observed['omni_core'] = min(observed['omni_core'], groups['standalone']['omni_core'])
    updated = {module: max(floor, observed[module]) for module, floor in floors.items()}
    if updated != floors:
        floors_path.write_text(json.dumps(updated, indent=2, sort_keys=True) + '\n')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.exit(f'Usage: {sys.argv[0]} <min_tests.json> <counts directory>')
    try:
        ratchet(Path(sys.argv[1]), Path(sys.argv[2]))
    except (OSError, ValueError) as error:
        sys.exit(f'Cannot ratchet test floors: {error}')
