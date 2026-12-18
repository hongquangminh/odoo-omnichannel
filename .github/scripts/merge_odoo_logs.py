"""Merge shard Odoo logs into one log whose per-module stats are the sums.

check_odoo_log.py keeps the first stats line per module. Shard logs must be
collapsed first so the minimum is compared to the total, not to one half.
"""
import re
import sys
from pathlib import Path

STATS = re.compile(r'odoo\.tests\.stats: (\w+): (\d+) tests? ([\d.]+)s\b')


def merge(logs):
    counts = {}
    seconds = {}
    order = []
    kept = []
    for text in logs:
        for line in text.splitlines(keepends=True):
            match = STATS.search(line)
            if not match:
                kept.append(line)
                continue
            module, count, elapsed = match.group(1), int(match.group(2)), float(match.group(3))
            if module not in counts:
                order.append(module)
            counts[module] = counts.get(module, 0) + count
            seconds[module] = seconds.get(module, 0.0) + elapsed
    body = ''.join(kept)
    if body and not body.endswith('\n'):
        body += '\n'
    for module in order:
        body += (
            f'2026-01-01 00:00:00,000 1 INFO ci odoo.tests.stats: '
            f'{module}: {counts[module]} tests {seconds[module]:.2f}s 0 queries\n'
        )
    return body


def main(argv):
    if len(argv) < 3:
        print(f'Usage: {argv[0]} <merged log> <shard log> [<shard log> ...]', file=sys.stderr)
        return 2
    paths = [Path(path) for path in argv[2:]]
    missing = [str(path) for path in paths if not path.is_file()]
    if missing:
        print(f'Error: log file not found: {", ".join(missing)}', file=sys.stderr)
        return 2
    Path(argv[1]).write_text(merge(path.read_text(errors='replace') for path in paths))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
