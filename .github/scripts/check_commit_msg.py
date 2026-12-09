"""Check the first line of a commit message against the repository convention."""
from pathlib import Path
import re
import sys

TITLE = re.compile(r'(feat|fix|chore|test|docs)(\([^()\s]+\))?: \S.*')


def main(message_file):
    lines = Path(message_file).read_text(encoding='utf-8').splitlines()
    if lines and TITLE.fullmatch(lines[0]):
        return 0
    print('Expected <type>: <description> or <type>(<scope>): <description>. '
          'Allowed types: feat, fix, chore, test, docs.', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1]))
