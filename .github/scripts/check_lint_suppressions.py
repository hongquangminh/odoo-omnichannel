"""Cap Pylint suppressions per tracked Python file and message.

The baseline allows existing counts. Remove obsolete allowances as debt is cleaned up.
"""
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tokenize

ROOT = Path(__file__).resolve().parents[2]
BASELINE = ROOT / '.github' / 'lint_suppressions.json'
PRAGMA = re.compile(r'\bpylint:\s*([^#;]*)')
DISABLE = re.compile(r'\b(disable(?:-msg|-next)?)\s*=\s*([\w-]+(?:\s*,\s*[\w-]+)*)')
BROAD = 'broad-exception-caught'
BROAD_ALIASES = {BROAD, 'broad-except', 'w0703', 'w0718'}
BROAD_SELECTORS = {BROAD, 'all', 'w', 'exceptions'}


def suppressions(path):
    """Return the line numbers of module-level and broad exception suppressions."""
    file_level = defaultdict(list)
    broad = []
    in_statement = False
    seen_code = False
    with path.open('rb') as source:
        for token in tokenize.tokenize(source.readline):
            if token.type == tokenize.NEWLINE:
                in_statement = False
            elif token.type == tokenize.COMMENT:
                pragma = PRAGMA.search(token.string)
                if not pragma:
                    continue
                line, column = token.start
                module_comment = not in_statement and (column == 0 or not seen_code)
                codes = set()
                module_codes = set()
                for action, names in DISABLE.findall(pragma[1]):
                    names = {name.strip().lower() for name in names.split(',')}
                    names = {BROAD if name in BROAD_ALIASES else name for name in names}
                    codes.update(names)
                    if action != 'disable-next' and module_comment:
                        module_codes.update(names)
                for code in module_codes:
                    file_level[code].append(line)
                if codes & BROAD_SELECTORS:
                    broad.append(line)
            elif token.type not in (tokenize.ENCODING, tokenize.NL, tokenize.INDENT, tokenize.DEDENT):
                in_statement = True
                seen_code = True
    return file_level, broad


def tracked_python_files(root):
    listing = subprocess.check_output(['git', 'ls-files', '-z', '--', '*.py'], cwd=root)
    return sorted(set(os.fsdecode(listing).split('\0')) - {''})


def check(root, baseline):
    """Report overages by path and code so one file cannot spend another file's allowance."""
    violations = []
    for name in tracked_python_files(root):
        path = root / name
        if not path.exists():
            continue
        try:
            file_level, broad = suppressions(path)
        except (SyntaxError, tokenize.TokenError) as error:
            raise ValueError(f'{name}: {error}') from error
        file_limits = baseline['file_level'].get(name, {})
        for code, lines in sorted(file_level.items()):
            limit = file_limits.get(code, 0)
            for line in lines[limit:]:
                violations.append(f'{name}:{line}: file-level disable={code} exceeds baseline ({len(lines)} > {limit})')
        limit = baseline['broad_exception_caught'].get(name, 0)
        for line in broad[limit:]:
            violations.append(f'{name}:{line}: disable={BROAD} exceeds baseline ({len(broad)} > {limit})')
    return violations


def main():
    try:
        violations = check(ROOT, json.loads(BASELINE.read_text(encoding='utf-8')))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f'Cannot check lint suppressions: {error}', file=sys.stderr)
        return 2
    if violations:
        print('\n'.join(violations), file=sys.stderr)
        print('Remove the new suppressions and fix the Pylint findings. Catch specific exceptions '
              'instead of suppressing broad-exception-caught.', file=sys.stderr)
        return 1
    print('Lint suppressions are within the baseline.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
