"""Fail CI when a test that proves two modules together did not run, or was skipped, in the Odoo log.

These tests live in one module but need another one installed (omni_shopee_invoice + omni_shopee_return for the
refund-pairs proof, omni_mrp + omni_shopee_return_mrp for the kit return). When the module list of a job loses one of
them, Odoo silently skips or never collects the test and the per-module test count can still pass. The check is made
by method name, never by class name alone, on the two line shapes of Odoo 20::

    ... INFO <db> odoo.addons.<module>.tests.<file>: Starting <Class>.<method> ...
    ... INFO <db> odoo.addons.<module>.tests.<file>: skipped <Class>.<method> : <reason>
"""
import os
from pathlib import Path
import re
import sys

CROSS_MODULE_TESTS = (
    'TestRefundPairsWithPhase8.test_the_adjustment_account_keeps_only_the_return_shipping',
    'TestWalletKitReturn.test_a_return_of_a_combo_missing_components_has_no_credit_note_'
    'and_the_wallet_line_waits_then_reviews',
    'TestWalletKitReturn.test_once_every_component_is_received_the_credit_note_is_created_'
    'and_the_wallet_pays_it',
)


def check_log(text, expected=CROSS_MODULE_TESTS):
    """Return one diagnostic per expected test that never started or was skipped."""
    problems = []
    for name in expected:
        quoted = re.escape(name)
        started = re.search(rf'^\S+ \S+ \d+ INFO \S+ \S+: Starting {quoted} \.\.\.$', text, re.MULTILINE)
        skipped = re.search(rf'^\S+ \S+ \d+ INFO \S+ \S+: skipped {quoted} : ', text, re.MULTILINE)
        if skipped:
            problems.append(f'SKIPPED: {name}: {skipped.group(0).strip()}')
        elif not started:
            problems.append(f'MISSING: no "Starting {name} ..." line in the log')
    return problems


def main(argv):
    if len(argv) != 2:
        print(f'Usage: {argv[0]} <odoo log file>', file=sys.stderr)
        return 2
    path = Path(argv[1])
    if not path.is_file():
        print(f'Error: log file {path} not found', file=sys.stderr)
        return 2
    text = path.read_text(errors='replace')
    problems = []
    rows = ['| Required test | Result |', '| --- | --- |']
    for name in CROSS_MODULE_TESTS:
        diagnostics = check_log(text, (name,))
        problems.extend(diagnostics)
        result = diagnostics[0].split(':', 1)[0] if diagnostics else 'PASS'
        rows.append(f'| {name} | {result} |')

    if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
        with Path(summary).open('a') as stream:
            stream.write('### Required cross-module tests\n\n' + '\n'.join(rows) + '\n\n')
    if problems:
        print('Cross-module tests did not run:\n' + '\n'.join(problems), file=sys.stderr)
        return 1
    print(f'Checked {len(CROSS_MODULE_TESTS)} cross-module tests in {path}: all started, none skipped')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
