"""Check Odoo manifests are valid dicts, Community-only, and respect module boundaries."""
import ast
from pathlib import Path
import sys

EE_MODULES = frozenset({
    'sale_shopee',
    'sale_tiktok',
    'sale_lazada',
    'sale_amazon',
    'account_accountant',
    'web_enterprise',
    'stock_barcode',
    'sign',
    'helpdesk',
    'planning',
    'documents',
    'studio',
    'web_studio',
    'social',
    'marketing_automation',
    'quality_control',
    'mrp_plm',
    'timesheet_grid',
    'sale_subscription',
})
CONNECTOR_PREFIXES = ('omni_shopee', 'omni_lazada', 'omni_tiktok', 'omni_tiki')


def validate_manifest(path):
    """Return a list of error strings for one ``__manifest__.py`` path."""
    errors = []
    try:
        manifest = ast.literal_eval(path.read_text(encoding='utf-8'))
    except (OSError, SyntaxError, ValueError) as error:
        return [f'{path}: {error}']
    if not isinstance(manifest, dict) or not isinstance(manifest.get('name'), str) or not manifest['name']:
        return [f'{path}: expected a manifest dictionary with a nonempty name']

    depends = manifest.get('depends', [])
    if not isinstance(depends, list) or not all(isinstance(dep, str) and dep.strip() for dep in depends):
        return [f'{path}: depends must be a list of nonempty module names']

    ee_hits = sorted(dep for dep in depends if dep in EE_MODULES)
    if ee_hits:
        errors.append(
            f"{path}: [compat-ee-depends] depends on Enterprise module(s) {', '.join(ee_hits)}; "
            "keep manifests Community-only and guard optional EE behavior via 'model.name' in self.env."
        )

    if path.parent.name == 'omni_core':
        connector_hits = sorted(
            dep for dep in depends if dep.startswith(CONNECTOR_PREFIXES)
        )
        if connector_hits:
            errors.append(
                f"{path}: [arch-core-no-connector-depends] omni_core must not depend on connector(s) "
                f"{', '.join(connector_hits)}."
            )
    return errors


def main(paths):
    failed = False
    for path in map(Path, paths):
        errors = validate_manifest(path)
        for error in errors:
            print(error, file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
