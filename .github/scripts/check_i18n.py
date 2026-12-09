"""Require a complete Vietnamese catalog for each Odoo-exported template."""
import re
import sys
from collections import Counter
from pathlib import Path

import polib

MODULES = (
    'omni_core', 'omni_shopee', 'omni_shopee_return', 'omni_shopee_payment', 'omni_mrp', 'omni_shopee_return_mrp',
    'omni_shopee_invoice', 'omni_shopee_wallet', 'omni_shopee_report',
)
PLACEHOLDER = re.compile(r'%(?:\([^)]+\))?[#0 +\-]*(?:\d+|\*)?(?:\.(?:\d+|\*))?[hlL]?[diouxXeEfFgGcrsa%]')
VIETNAMESE = re.compile('[À-ỹ]')


def validate_module(path):
    """Return catalog defects; obsolete entries never satisfy a missing translation."""
    template = polib.pofile(str(path / 'i18n' / (path.name + '.pot')))
    catalog = polib.pofile(str(path / 'i18n' / 'vi.po'))
    errors = []
    sources = {entry.msgid for entry in template if not entry.obsolete}
    translated = {entry.msgid: entry for entry in catalog if not entry.obsolete}
    if not sources:
        errors.append('empty template')
    if len(translated) != len([entry for entry in catalog if not entry.obsolete]):
        errors.append('duplicate msgid')
    for source in sorted(sources | translated.keys()):
        if source not in sources:
            errors.append(f'obsolete source: {source!r}')
        if VIETNAMESE.search(source):
            errors.append(f'non-English source: {source!r}')
        entry = translated.get(source)
        if entry is None or not entry.msgstr.strip() or entry.fuzzy:
            errors.append(f'missing translation: {source!r}')
        elif Counter(PLACEHOLDER.findall(source)) != Counter(PLACEHOLDER.findall(entry.msgstr)):
            errors.append(f'placeholder mismatch: {source!r}')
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
