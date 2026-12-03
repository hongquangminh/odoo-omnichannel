"""Check that Odoo manifests are literal dictionaries with a module name."""
import ast
from pathlib import Path
import sys


def main(paths):
    failed = False
    for path in map(Path, paths):
        try:
            manifest = ast.literal_eval(path.read_text(encoding='utf-8'))
            if not isinstance(manifest, dict) or not isinstance(manifest.get('name'), str) or not manifest['name']:
                raise ValueError('expected a manifest dictionary with a nonempty name')
        except (OSError, SyntaxError, ValueError) as error:
            print(f'{path}: {error}', file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
