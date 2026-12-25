"""Require a complete Vietnamese catalog for each Odoo-exported template."""
import ast
import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path

import polib

MODULES = (
    'omni_core', 'omni_shopee', 'omni_shopee_return', 'omni_shopee_payment', 'omni_mrp', 'omni_shopee_return_mrp',
    'omni_shopee_invoice', 'omni_shopee_wallet', 'omni_shopee_report',
)
PLACEHOLDER = re.compile(r'%(?:\([^)]+\))?[#0 +\-]*(?:\d+|\*)?(?:\.(?:\d+|\*))?[hlL]?[diouxXeEfFgGcrsa%]')


def python_messages(module):
    """Find literal env._ and _lt calls even when both catalogs are stale."""
    for path in module.rglob('*.py'):
        if {'tests', 'migrations'} & set(path.relative_to(module).parts):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'), filename=str(path))):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            func = node.func
            if ((isinstance(func, ast.Name) and func.id == '_lt')
                    or (isinstance(func, ast.Attribute) and func.attr == '_')):
                message = node.args[0]
                if isinstance(message, ast.Constant) and isinstance(message.value, str):
                    yield message.value


def validate_module(path):
    """Return catalog defects; obsolete entries never satisfy a missing translation."""
    template = polib.pofile(str(path / 'i18n' / (path.name + '.pot')))
    catalog = polib.pofile(str(path / 'i18n' / 'vi.po'))
    errors = []
    sources = {entry.msgid: entry for entry in template if not entry.obsolete}
    translated = {entry.msgid: entry for entry in catalog if not entry.obsolete}
    # Odoo 20 uses the first README as the module description unless the manifest supplies one.
    manifest = path / '__manifest__.py'
    if manifest.is_file():
        description = ast.literal_eval(manifest.read_text(encoding='utf-8')).get('description')
        source_file = manifest
        if not description:
            for name in ('README.rst', 'README.md', 'README.txt', 'README'):
                source_file = path / name
                if source_file.is_file():
                    description = source_file.read_text(encoding='utf-8')
                    break
        if description and description not in sources:
            errors.append(f'missing module description from {source_file.name} in template')
    for message in sorted(set(python_messages(path)) - sources.keys()):
        errors.append(f'missing from template: {message!r}')
    if not sources:
        errors.append('empty template')
    if len(translated) != len([entry for entry in catalog if not entry.obsolete]):
        errors.append('duplicate msgid')
    for source in sorted(sources.keys() | translated.keys()):
        if source not in sources:
            errors.append(f'obsolete source: {source!r}')
        if any(char.isalpha() and not char.isascii() for char in unicodedata.normalize('NFKC', source)):
            errors.append(f'non-English source: {source!r}')
        entry = translated.get(source)
        if entry is None or not entry.msgstr.strip() or entry.fuzzy:
            errors.append(f'missing translation: {source!r}')
        elif Counter(PLACEHOLDER.findall(source)) != Counter(PLACEHOLDER.findall(entry.msgstr)):
            errors.append(f'placeholder mismatch: {source!r}')
        if entry is not None and source in sources and set(entry.occurrences) != set(sources[source].occurrences):
            errors.append(f'reference mismatch: {source[:100]!r}')
    if catalog.metadata.get('Language') != 'vi_VN':
        errors.append('expected Language: vi_VN')
    return errors


def main():
    """Validate all catalogs from any working directory."""
    root = Path(__file__).resolve().parents[2]
    errors = []
    for module in MODULES:
        defects = validate_module(root / module)
        errors.extend(f'{module}: {defect}' for defect in defects)
        print(f'{module}: {len(defects)} catalog defect(s)')
    if errors:
        print('\n'.join(errors), file=sys.stderr)
    return bool(errors)


if __name__ == '__main__':
    sys.exit(main())
