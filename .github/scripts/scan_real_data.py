"""Gate: fail when a diff re-uses real data from the private reference repository.

Compares only the lines ADDED by the diff against the string and number literals of
a private reference codebase (the real system the modules were ported from). The
reference repository is never part of this repo: pass it with --ref-repo/--ref-rev
(or OMNI_REAL_DATA_REPO/OMNI_REAL_DATA_REV).

Two sets are checked:
  A (identifiers): identifier-like strings (12+ chars of [A-Za-z0-9_-], at least one digit, as
     order/transaction codes have; --all-identifiers drops the digit rule for small fix diffs, where
     ported field names would otherwise drown the signal) found in both the added lines and the
     reference, and any literal of 15+ digits that is not synthetic
     (synthetic fixtures start with --synthetic-prefix, default 990101).
  B (wallet figures): numbers of 4+ digits (outside the trivial list) found in both, plus every
     token of the optional --deny-file (one forbidden value per line, kept outside the repo).

Exit codes: 0 clean, 1 real data found, 2 the scan could not run (never read 2 as clean).
Matches are masked in the output (prefix, length, hash) because the output reaches PR comments.
Pass --show-values only on a local terminal.
"""
import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys

SCANNED_SUFFIXES = ('.py', '.xml', '.csv', '.json', '.po', '.pot', '.rst', '.md', '.yml', '.yaml', '.sql', '.txt',
                    '.js', '.html', '.sh', '.conf')
TRIVIAL_NUMBERS = {str(number) for number in range(1000)} | {'1000', '2000', '3000', '10.0', '5.0'}
NUMBER_RE = re.compile(r'(?<![\w.])-?\d+(?:\.\d+)?(?![\w.])')
STRING_RE = re.compile(r"'([^'\n]{4,})'|\"([^\"\n]{4,})\"")
IDENTIFIER_RE = re.compile(r'[A-Za-z0-9_\-]{12,}')
LONG_DIGITS_RE = re.compile(r'\d{15,}')


class ScanError(Exception):
    """The scan could not run; the caller must exit 2."""


def git(repo, *args):
    result = subprocess.run(
        ['git', '-C', str(repo), *args], capture_output=True, text=True, errors='replace', check=False)
    if result.returncode:
        raise ScanError(f'git {" ".join(args)} failed in {repo}: {result.stderr.strip()}')
    return result.stdout


def literals(text):
    """Return (numbers, strings) found in text."""
    numbers = {match.group(0).lstrip('-') for match in NUMBER_RE.finditer(text)}
    strings = {match.group(1) or match.group(2) for match in STRING_RE.finditer(text)}
    return numbers, strings


def reference_text(ref_repo, ref_rev, ref_pattern):
    pattern = re.compile(ref_pattern)
    names = [
        name for name in git(ref_repo, 'ls-tree', '-r', '--name-only', ref_rev).split('\n')
        if pattern.search(name)]
    if not names:
        raise ScanError(f'no file of {ref_repo}@{ref_rev} matches --ref-pattern {ref_pattern!r}')
    return names, '\n'.join(git(ref_repo, 'show', f'{ref_rev}:{name}') for name in names)


def added_lines(repo, base, worktree):
    """Added lines of the diff, limited to scanned file types; deleted files and binaries are skipped.

    With worktree, untracked non-ignored files are scanned as added lines too.
    """
    args = ['-c', 'core.quotePath=false', 'diff', '-U0', '--no-color', '--diff-filter=d']
    args += ['HEAD'] if worktree else [f'{base}...HEAD']
    lines, current = [], None
    for line in git(repo, *args).split('\n'):
        if line.startswith('+++ '):
            current = line[4:].removeprefix('b/') if line != '+++ /dev/null' else None
        elif line.startswith('+') and current and current.endswith(SCANNED_SUFFIXES):
            lines.append(line[1:])
    if worktree:
        lines += untracked_lines(repo)
    return lines


def untracked_lines(repo):
    """Lines of untracked, non-ignored files of scanned types; binary, missing or unreadable files are skipped."""
    output = subprocess.run(
        ['git', '-C', str(repo), 'ls-files', '--others', '--exclude-standard', '-z'],
        capture_output=True, check=False)
    if output.returncode:
        raise ScanError(f'git ls-files failed in {repo}: {output.stderr.decode(errors="replace").strip()}')
    lines = []
    for raw_name in output.stdout.split(b'\0'):
        if not raw_name:
            continue
        name = os.fsdecode(raw_name)
        path = Path(repo) / name
        if not name.endswith(SCANNED_SUFFIXES) or path.is_symlink() or not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if b'\0' in data:
            continue
        lines.extend(data.decode('utf-8', errors='replace').splitlines())
    return lines


def mask(value, show_values):
    if show_values:
        return value
    digest = hashlib.sha1(value.encode()).hexdigest()[:8]
    return f'{value[:2]}*** (len {len(value)}, sha1 {digest})'


def load_tokens(path):
    if not path:
        return set()
    file = Path(path)
    if not file.is_file():
        raise ScanError(f'file not found: {path}')
    return {line.strip() for line in file.read_text().splitlines() if line.strip() and not line.startswith('#')}


def scan(added, ref_text, synthetic_prefix, deny, allow, all_identifiers=False):
    """Return {'A': [...], 'B': [...]} of real values found in the added text."""
    add_text = '\n'.join(added)
    add_numbers, add_strings = literals(add_text)
    ref_numbers, ref_strings = literals(ref_text)
    set_a = {value for value in add_strings & ref_strings if IDENTIFIER_RE.fullmatch(value)
             and (all_identifiers or any(char.isdigit() for char in value))}
    set_a |= {value for value in LONG_DIGITS_RE.findall(add_text) if not value.startswith(synthetic_prefix)}
    set_b = {value for value in add_numbers & ref_numbers
             if value not in TRIVIAL_NUMBERS and len(value.replace('.', '')) >= 4}
    set_b |= {token for token in deny if token in add_text}
    return {'A': sorted(set_a - allow), 'B': sorted(set_b - allow)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--repo', default='.', help='repository holding the diff (default: current directory)')
    parser.add_argument('--base', default='origin/main', help='diff base; scans base...HEAD (default: origin/main)')
    parser.add_argument('--worktree', action='store_true',
                        help='scan uncommitted changes (git diff HEAD) and untracked non-ignored files instead')
    parser.add_argument('--ref-repo', default=os.environ.get('OMNI_REAL_DATA_REPO'), help='private reference repo')
    parser.add_argument('--ref-rev', default=os.environ.get('OMNI_REAL_DATA_REV'), help='reference revision')
    parser.add_argument('--ref-pattern', default=os.environ.get('OMNI_REAL_DATA_PATTERN', r'\.py$'),
                        help='regex of reference files to read (default: any .py)')
    parser.add_argument('--synthetic-prefix', default='990101', help='prefix of synthetic 15+ digit fixtures')
    parser.add_argument('--deny-file', help='file outside the repo: one forbidden real value per line')
    parser.add_argument('--allow-file', help='file: one reviewed false-positive value per line')
    parser.add_argument('--all-identifiers', action='store_true',
                        help='also flag identifiers without digits (noisy on large diffs of ported code)')
    parser.add_argument('--show-values', action='store_true', help='print raw matches (local terminal only)')
    args = parser.parse_args(argv)
    try:
        if not args.ref_repo or not args.ref_rev:
            raise ScanError('--ref-repo and --ref-rev (or OMNI_REAL_DATA_REPO/OMNI_REAL_DATA_REV) are required')
        names, ref_text = reference_text(args.ref_repo, args.ref_rev, args.ref_pattern)
        added = added_lines(args.repo, args.base, args.worktree)
        found = scan(added, ref_text, args.synthetic_prefix, load_tokens(args.deny_file), load_tokens(args.allow_file),
                     args.all_identifiers)
    except ScanError as error:
        print(f'SCAN NOT RUN: {error}', file=sys.stderr)
        return 2
    print(f'reference files: {len(names)} | added lines scanned: {len(added)}')
    for label, title in (('A', 'identifiers'), ('B', 'wallet figures')):
        print(f'set {label} ({title}): {len(found[label])} hit(s)')
        for value in found[label]:
            print(f'  - {mask(value, args.show_values)}')
    return 1 if found['A'] or found['B'] else 0


if __name__ == '__main__':
    sys.exit(main())
