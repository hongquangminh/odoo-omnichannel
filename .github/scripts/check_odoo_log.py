"""Plan CI test groups, verify Odoo test counts and report timings."""
import json
import os
from pathlib import Path
import re
import sys

MIN_TESTS = Path(__file__).resolve().parents[1] / 'min_tests.json'
FINANCE_GROUP = {'omni_shopee_invoice', 'omni_shopee_wallet', 'omni_shopee_report'}
ERROR_LINE = re.compile(r'^\d{4}-\d{2}-\d{2} [0-9:,]+ \d+ (ERROR|CRITICAL) .+', re.MULTILINE)
LOG_LINE = re.compile(r'^\d{4}-\d{2}-\d{2} [0-9:,]+ \d+ [A-Z]+ ')
# An Odoo registry reload can leave positive module stats but reset the result to zero.
# Check every summary, including those retained from individual shards.
EMPTY_RESULT = re.compile(
    r'^\S+ \S+ \d+ (?:INFO|WARNING) \S+ odoo\.tests\.result: 0 failed, 0 error\(s\) of 0 tests\b',
    re.MULTILINE,
)
MAX_FAILURE_LINES = 400
STATS_LINE = re.compile(r'odoo\.tests\.stats: (\w+): (\d+) tests? ([\d.]+)s\b')


def read_minimums(path):
    minimums = json.loads(path.read_text())
    if not isinstance(minimums, dict) or not minimums:
        raise ValueError(f'{path.name} must contain a non-empty mapping of module names to test minimums')
    for module, minimum in minimums.items():
        if not re.fullmatch(r'[a-z][a-z0-9_]*', module):
            raise ValueError(f'invalid module name {module!r} in {path.name}')
        if type(minimum) is not int or minimum <= 0:
            raise ValueError(f'minimum for {module} must be a positive integer in {path.name}')
    return minimums


def test_matrix(baseline=None):
    minimums = read_minimums(MIN_TESTS)
    if baseline is not None:
        for module, minimum in read_minimums(Path(baseline)).items():
            if module not in minimums:
                raise ValueError(f'{module} removed from {MIN_TESTS.name}')
            if minimums[module] < minimum:
                raise ValueError(f'{module} lowered from {minimum} to {minimums[module]} in {MIN_TESTS.name}')

    if not {'omni_core', 'omni_shopee'} <= minimums.keys():
        raise ValueError(f'{MIN_TESTS.name} must include omni_core and omni_shopee for the dedicated jobs')

    # The dedicated Shopee job checks omni_shopee. Everything else is assigned
    # here, with omni_core also checked by its standalone job.
    matrix = {'include': [
        {
            'group': 'Core, returns, payment and MRP',
            'modules': ','.join(sorted(minimums.keys() - FINANCE_GROUP - {'omni_shopee'})),
            'cross_module_gate': 'false',
        },
        {
            'group': 'Invoice and wallet',
            'modules': ','.join(sorted(minimums.keys() & FINANCE_GROUP)),
            'cross_module_gate': 'true',
        },
    ]}
    if not matrix['include'][1]['modules']:
        raise ValueError(f'{MIN_TESTS.name} must include modules for the finance test group')
    return matrix


def failure_blocks(log):
    """Return each ERROR or CRITICAL log line with the traceback that follows it."""
    kept = []
    inside = False
    for line in log.splitlines():
        if LOG_LINE.match(line):
            inside = bool(ERROR_LINE.match(line))
        if inside:
            kept.append(line)
    return kept


def main(logfile, modules, counts_output=None):
    try:
        log = Path(logfile).read_text(errors='replace')
        minimums = json.loads(MIN_TESTS.read_text())
    except (OSError, ValueError) as error:
        print(f'Error reading log file or {MIN_TESTS.name}: {error}', file=sys.stderr)
        return 1

    errors = ERROR_LINE.findall(log)
    if errors:
        print(f'Check failed: found ERROR or CRITICAL log lines in {logfile}', file=sys.stderr)
        blocks = failure_blocks(log)
        print('\n'.join(blocks[:MAX_FAILURE_LINES]), file=sys.stderr)
        if len(blocks) > MAX_FAILURE_LINES:
            print(f'... {len(blocks) - MAX_FAILURE_LINES} more lines in the Odoo log artifact', file=sys.stderr)

    empty_results = EMPTY_RESULT.findall(log)
    for result in empty_results:
        print(f'Check failed: {result}. Run tests separately from module upgrades.', file=sys.stderr)

    stats = {}
    for module, count, seconds in STATS_LINE.findall(log):
        stats.setdefault(module, (int(count), seconds))
    rows = ['| Module | Tests | Minimum | Test time | Result |', '| --- | ---: | ---: | ---: | --- |']
    passed = not errors and not empty_results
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
        result = 'FAIL' if problem or errors or empty_results else 'PASS'
        time = f'{seconds}s' if seconds is not None else '-'
        rows.append(f'| {module} | {count if count is not None else "-"} | '
                    f'{minimum if valid_minimum else "-"} | {time} | {result} |')

    report = '\n'.join(rows)
    print(report)
    if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
        with Path(summary).open('a') as stream:
            stream.write(f'### Odoo test counts and timings\n\n{report}\n\n')
    if passed and counts_output:
        Path(counts_output).write_text(json.dumps({module: stats[module][0] for module in modules}) + '\n')
    return int(not passed)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--matrix'] and len(sys.argv) <= 3:
        try:
            print(json.dumps(test_matrix(*sys.argv[2:])))
        except (OSError, ValueError) as error:
            sys.exit(f'Check failed: {error}')
        sys.exit(0)
    if len(sys.argv) < 3 or sys.argv[1] == '--matrix':
        sys.exit(f'Usage: {sys.argv[0]} <odoo log file> <module> [<module> ...] | --matrix [<baseline JSON>]')
    sys.exit(main(sys.argv[1], sys.argv[2:], os.environ.get('ODOO_TEST_COUNTS_OUTPUT')))
