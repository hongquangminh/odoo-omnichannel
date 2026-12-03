"""Verify Odoo test counts and report per-module timings."""
import json
import os
from pathlib import Path
import re
import sys

MIN_TESTS = Path(__file__).resolve().parents[1] / 'min_tests.json'
ERROR_LINE = re.compile(r'^\d{4}-\d{2}-\d{2} [0-9:,]+ \d+ (ERROR|CRITICAL) .+', re.MULTILINE)
STATS_LINE = re.compile(r'odoo\.tests\.stats: (\w+): (\d+) tests? ([\d.]+)s\b')


def main(logfile, modules):
    try:
        log = Path(logfile).read_text(errors='replace')
        minimums = json.loads(MIN_TESTS.read_text())
    except (OSError, ValueError) as error:
        print(f'Error reading log file or {MIN_TESTS.name}: {error}', file=sys.stderr)
        return 1

    errors = ERROR_LINE.findall(log)
    if errors:
        print(f'Check failed: found ERROR or CRITICAL log lines in {logfile}', file=sys.stderr)

    stats = {}
    for module, count, seconds in STATS_LINE.findall(log):
        stats.setdefault(module, (int(count), seconds))
    rows = ['| Module | Tests | Minimum | Test time | Result |', '| --- | ---: | ---: | ---: | --- |']
    passed = not errors
    for module in modules:
        minimum = minimums.get(module) if isinstance(minimums, dict) else None
        count, seconds = stats.get(module, (None, None))
        valid_minimum = type(minimum) is int and minimum > 0
        if not valid_minimum:
            problem = f'minimum for {module} must be a positive integer in {MIN_TESTS.name}'
        elif count is None:
            problem = f'no test stats line found for {module} in {logfile}'
        elif count < minimum:
            problem = f'{module} ran {count} tests, expected at least {minimum}'
        else:
            problem = ''
        if problem:
            print(f'Check failed: {problem}', file=sys.stderr)
        passed = passed and not problem
        result = 'FAIL' if problem or errors else 'PASS'
        time = f'{seconds}s' if seconds is not None else '-'
        rows.append(f'| {module} | {count if count is not None else "-"} | '
                    f'{minimum if valid_minimum else "-"} | {time} | {result} |')

    report = '\n'.join(rows)
    print(report)
    if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
        with Path(summary).open('a') as stream:
            stream.write(f'### Odoo test counts and timings\n\n{report}\n\n')
    return int(not passed)


if __name__ == '__main__':
    if len(sys.argv) < 3:
        sys.exit(f'Usage: {sys.argv[0]} <odoo log file> <module> [<module> ...]')
    sys.exit(main(sys.argv[1], sys.argv[2:]))
